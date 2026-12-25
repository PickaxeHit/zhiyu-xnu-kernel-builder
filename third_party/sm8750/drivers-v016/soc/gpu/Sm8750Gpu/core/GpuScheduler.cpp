/* SPDX-License-Identifier: MIT */
#include "GpuScheduler.h"
#include "A830Regs.h"
#include "AdrenoPM4.h"
#ifndef ADRENO830_HOST_TEST
#include "FrameTrace.h"
extern "C" ErhaiTraceRing erhai_trace_gpu;
#endif

static bool passed(uint32_t fence,uint32_t seq) {return int32_t(fence-seq)>=0;}

bool GpuScheduler::init(A830Rings *rings)
{
    rings_=rings;
    return completion_.init();
}

void GpuScheduler::add(GpuJob *job,bool desktop)
{
    pending_.add(job);
    if(!desktop)return;
    job->rank=GpuJob::Desktop;
    __atomic_fetch_add(&desktop_,1,__ATOMIC_RELAXED);
    hurry(job);
}

/* The desktop is as late as what it waits for, whoever's that is and whatever that waits for in turn. All of it is in the line already. */
void GpuScheduler::hurry(GpuJob *job)
{
    GpuJob *todo=nullptr;
    const auto need=[&](GpuMoment moment) {
        for(GpuJob *other=pending_.first;other && !moment.timeline->before(moment.value,A830Rings::High) && !moment.timeline->before(moment.value,A830Rings::Low);) {
            bool signals=false;
            for(unsigned i=0;i<other->signals;++i)
                signals|=other->signal()[i].timeline==moment.timeline && other->signal()[i].value>=moment.value;
            if((signals || (other->queue==moment.timeline && other->value<=moment.value)) && other->rank==GpuJob::Rest) {
                other->rank=GpuJob::Awaited;
                other->next_awaited=todo;todo=other;
            }
            if(signals)moment={other->queue,other->value-1},other=pending_.first;   /* it runs after its queue's earlier ones */
            else other=other->next;
        }
    };
    for(;job;) {
        for(unsigned i=0;!job->skipped && i<job->waits;++i)if(job->wait()[i].timeline)need(job->wait()[i]);
        job=todo;
        if(todo)todo=todo->next_awaited;
    }
}

bool GpuScheduler::runnable(GpuJob *job)
{
    const GpuTimeline &queue=*job->queue;
    const unsigned ring=ringOf(job);
    if(__atomic_load_n(&job->marking,__ATOMIC_ACQUIRE) || (job->cold && !job->skipped) || !queue.before(job->value-1,ring) ||
        __atomic_load_n(&queue.on_ring,__ATOMIC_RELAXED)>=RingDepth)return false;
    for(unsigned i=0;!job->skipped && i<job->waits;++i) {
        const GpuMoment &moment=job->wait()[i];
        if(moment.timeline && !moment.timeline->before(moment.value,ring))return false;
    }
    return true;
}

IOReturn GpuScheduler::emit(GpuJob *job)
{
    const unsigned on=ringOf(job);
    NativeAdrenoRing &ring=(*rings_)[on];
    size_t count=0;
    for(unsigned i=0;!job->skipped && i<job->ibs;++i) {
        const GpuIb &ib=job->ib()[i];
        if(i && ib.flags&GpuIbBegins)count+=ring.between(words_+count);
        AdrenoPM4Type7(A8XX_PM4_CP_INDIRECT_BUFFER,3,&words_[count++]);
        words_[count++]=uint32_t(ib.iova);words_[count++]=uint32_t(ib.iova>>32);words_[count++]=ib.dwords;
    }
    if(!count) {AdrenoPM4Type7(A8XX_PM4_CP_NOP,1,&words_[count++]);words_[count++]=0;}
    ring.useContext(job->context);
    const IOReturn status=ring.submitFramed(words_,count,&job->seq);
    if(status)return status;
    job->queue->promised[on]=job->value;
    for(unsigned i=0;i<job->signals;++i) {
        const GpuMoment &moment=job->signal()[i];
        if(moment.value>moment.timeline->promised[on])moment.timeline->promised[on]=moment.value;
    }
    __atomic_fetch_add(&job->queue->on_ring,1,__ATOMIC_RELAXED);
    if(job->rank==GpuJob::Rest)__atomic_fetch_add(&rest_,1,__ATOMIC_RELAXED);
    job->queue->served=++placed_;
#ifndef ADRENO830_HOST_TEST
    ERHAI_TRACE(&erhai_trace_gpu,kErhaiTraceGpuSubmit,job->seq,uint32_t(job->pid),job->context);
#endif
    {
        GpuHeld held(completion_);
        Lane &lane=lanes_[on];
        if(!lane.running.first)lane.busy_since=a830Now();
        lane.running.add(job);
    }
    return kIOReturnSuccess;
}

/* in_turn: the queues take turns, for there is one place for all of them. */
bool GpuScheduler::restMayGo(bool *in_turn) const
{
    *in_turn=__atomic_load_n(&desktop_,__ATOMIC_ACQUIRE) || a830Now()-__atomic_load_n(&desktop_at_,__ATOMIC_RELAXED)<a830NsToAbs(DesktopNs);
    return !*in_turn || !__atomic_load_n(&rest_,__ATOMIC_RELAXED);
}

static bool sooner(const GpuJob *job,const GpuJob *than,bool in_turn)
{
    if(job->rank!=than->rank)return job->rank>than->rank;
    return in_turn && job->rank==GpuJob::Rest && job->queue->served<than->queue->served;
}

IOReturn GpuScheduler::place(bool *placed)
{
    *placed=false;
    if(halted_)return kIOReturnSuccess;
    IOReturn status=kIOReturnSuccess;
    for(;;) {                                          /* a job placed can be what an earlier one waits for */
        bool in_turn;
        const bool rest=restMayGo(&in_turn);
        GpuJob **best=nullptr;
        for(GpuJob **at=&pending_.first;*at;at=&(*at)->next) {
            GpuJob *job=*at;
            if((job->rank==GpuJob::Rest && !rest) || !runnable(job))continue;
            if(!best || sooner(job,*best,in_turn))best=at;
        }
        if(!best)break;
        GpuJob *const job=*best,*const next=job->next;
        if((status=emit(job)))break;
        *best=next;
        if(!next)pending_.last=best;
        *placed=true;
    }
    complete();                                        /* a short one may have passed before it was on the list */
    return status==kIOReturnBusy?kIOReturnSuccess:status;   /* a full ring: its next completion places more */
}

/* Under completion_. */
void GpuScheduler::finish(GpuJob *job,const Lane &lane)
{
    GpuTimeline &queue=*job->queue;
    if(job->skipped && queue.faults.slots)queue.faults.slots->store(queue.faults.slot,job->value);
    if(job->rank==GpuJob::Desktop) {
        __atomic_store_n(&desktop_at_,a830Now(),__ATOMIC_RELAXED);
        __atomic_fetch_sub(&desktop_,1,__ATOMIC_RELEASE);
    }
    if(job->rank==GpuJob::Rest)__atomic_fetch_sub(&rest_,1,__ATOMIC_RELAXED);
    queue.run={job->seq,lane.busy_since,a830Now()};
    queue.advance(job->value);
    for(unsigned i=0;i<job->signals;++i)job->signal()[i].timeline->advance(job->signal()[i].value);
    __atomic_fetch_sub(&queue.on_ring,1,__ATOMIC_RELAXED);
    done_.add(job);
}

bool GpuScheduler::complete()
{
    rings_->look();
    GpuHeld held(completion_);
    bool any=false;
    for(unsigned ring=0;ring<A830Rings::Count;++ring) {
        Lane &lane=lanes_[ring];
        const uint32_t fence=(*rings_)[ring].completed();
#ifndef ADRENO830_HOST_TEST
        if(fence!=lane.seen)ERHAI_TRACE(&erhai_trace_gpu,kErhaiTraceGpuRetire,fence,lane.seen,0);
#endif
        lane.seen=fence;
        for(;lane.running.first && passed(fence,lane.running.first->seq);any=true)finish(lane.running.pop(),lane);
    }
    return any;
}

bool GpuScheduler::ran(const GpuMoment &moment,GpuRun *run)
{
    GpuHeld held(completion_);
    if(moment.timeline->value!=moment.value)return false;
    *run=moment.timeline->run;
    return true;
}

GpuJob *GpuScheduler::takeDone()
{
    GpuHeld held(completion_);
    return done_.take();
}

GpuJob *GpuScheduler::rewind(bool blame,uint32_t *replayed)
{
    complete();
    GpuJob *skipped=nullptr,*rest;
    {
        GpuHeld held(completion_);
        const unsigned current=rings_->current();
        GpuJobList back;
        if(GpuJob *first=lanes_[current].running.first;first && (blame || first->stood)) {
            skipped=lanes_[current].running.pop();
            skipped->skipped=true;
            finish(skipped,lanes_[current]);
        } else if(first)first->stood=true;
        for(Lane &lane:lanes_)back.add(lane.running);
        rest=back.first;
    }
    uint32_t count=0;
    if(skipped)for(unsigned i=0;i<skipped->signals;++i)skipped->signal()[i].timeline->forget();
    GpuJob **last=&rest;
    for(GpuJob *job=rest;job;job=job->next) {
        count+=!skipped || job->owner!=skipped->owner;last=&job->next;
        job->queue->forget();
        __atomic_store_n(&job->queue->on_ring,0,__ATOMIC_RELAXED);
        for(unsigned i=0;i<job->signals;++i)job->signal()[i].timeline->forget();
    }
    if(rest) {
        *last=pending_.first;
        if(!pending_.first)pending_.last=last;
        pending_.first=rest;
    }
    __atomic_store_n(&rest_,0,__ATOMIC_RELAXED);
    eachPending([this](GpuJob *job) {if(job->rank==GpuJob::Desktop)hurry(job);});   /* what they wait for was on a ring */
    *replayed=count;
    return skipped;
}

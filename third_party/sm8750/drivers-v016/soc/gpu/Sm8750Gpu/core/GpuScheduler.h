/* SPDX-License-Identifier: MIT */
#ifndef GPU_SCHEDULER_H
#define GPU_SCHEDULER_H
#include "GpuTimeline.h"
struct GpuConnection;
struct GpuSurface;

/* A submission, from the call until its fence passed and its references went. */
struct GpuJob {
    GpuJob *next=nullptr;                              /* on the list it is on */
    GpuConnection *owner=nullptr;
    GpuJob *earlier=nullptr,*later=nullptr;            /* its connection's unfinished jobs */
    uint64_t serial=0;                                 /* its place among its connection's jobs */
    GpuTimeline *queue=nullptr;
    uint64_t value=0;                                  /* the queue's value once it is done */
    uint32_t context=0,seq=0;                          /* the GPU state it runs in; the ring's number for it */
    int pid=0;
    enum Rank : uint8_t {Rest,Awaited,Desktop} rank=Rest;   /* the render server's go first, then what one of those waits for */
    GpuJob *next_awaited=nullptr;                      /* jobs whose own waits are to be looked at */
    GpuTimeline *held_by=nullptr;                      /* not in the line yet: on this timeline's list */
    GpuJob *next_marked=nullptr;                       /* jobs whose surfaces one thread marks */
    bool marking=false;                                /* that is not done: not on the ring yet */
    uint32_t cold=0;                                   /* of its surfaces, those whose pages are not the GPU's yet; under the scheduler's lock */
    bool skipped=false;                                /* it runs nothing and waits for nothing, and still signals */
    bool stood=false;                                  /* the GPU was in it when a recovery that blamed nobody began */
    uint16_t ibs=0,surfaces=0,writes=0,signals=0;      /* writes: how many of its surfaces, the first ones, it writes */
    uint16_t waits=0;                                  /* one per surface, for the write it follows, and the caller's */

    GpuMoment *wait() {return reinterpret_cast<GpuMoment *>(this+1);}
    GpuMoment *signal() {return wait()+waits;}
    GpuSurface **surface() {return reinterpret_cast<GpuSurface **>(signal()+signals);}
    GpuIb *ib() {return reinterpret_cast<GpuIb *>(surface()+surfaces);}
    static size_t bytes(size_t ibs,size_t surfaces,size_t waits,size_t signals)
    {return sizeof(GpuJob)+(waits+signals)*sizeof(GpuMoment)+surfaces*sizeof(GpuSurface *)+ibs*sizeof(GpuIb);}
};
inline void GpuJobList::add(GpuJob *job) {job->next=nullptr;*last=job;last=&job->next;}
inline GpuJob *GpuJobList::pop() {GpuJob *job=first;if(job && !(first=job->next))last=&first;return job;}

/* Which job of the line goes on a ring next, and what is done. The desktop's jobs and what they wait for go on the ring that can interrupt
 * the other; nobody can ask for it. A ring runs jobs one after another with the caches flushed between them. */
class GpuScheduler final {
public:
    enum : size_t {MaxIbs=(GpuMaxInput-sizeof(GpuSubmit))/sizeof(GpuIb)};
    /* A queue's next job waits in software while two of its jobs are on the rings: one runs, one is ready behind it, and a process that
     * submits many stands in front of everyone else's work with no more than that. */
    enum : unsigned {RingDepth=2};
    /* While the desktop is at work, everybody else together has one job on their ring: what the desktop waits for, and shares a queue or a
     * surface with a job there, has no more than that in front of it. */
    static constexpr uint64_t DesktopNs=33333333;      /* at work: until two refreshes of a 60 Hz screen after its last job */
    /* The caller's lock serializes everything but complete() and takeDone(). */
    bool init(A830Rings *);
    void add(GpuJob *,bool desktop);
    bool pending() const {return __atomic_load_n(&pending_.first,__ATOMIC_RELAXED)!=nullptr;}
    /* Puts every job that can run on its ring; placed: whether there was one. The GPU is held awake. */
    IOReturn place(bool *placed);
    void halt(bool halted) {halted_=halted;}
    /* Any context, the fence interrupt's included: publishes what the rings finished; whether that was anything. */
    bool complete();
    bool running() const
    {
        return __atomic_load_n(&lanes_[0].running.first,__ATOMIC_RELAXED) || __atomic_load_n(&lanes_[1].running.first,__ATOMIC_RELAXED);
    }
    GpuJob *takeDone();
    /* False when the timeline has moved on since. */
    bool ran(const GpuMoment &,GpuRun *);
    /* The GPU stopped for a recovery. The job it stood in is skipped when the hang can be a job's fault (or it stood there twice); the rest
     * go back to the front of the line. replayed: how many, without those of the same program. */
    GpuJob *rewind(bool blame,uint32_t *replayed);
    template<class F> void eachPending(F f) {for(GpuJob *job=pending_.first;job;job=job->next)f(job);}
    GpuSpin &completion() {return completion_;}

private:
    A830Rings *rings_=nullptr;
    /* A ring's jobs, in its order; since when it has had any; its fence at the last look, for the trace. */
    struct Lane {GpuJobList running;uint64_t busy_since=0;uint32_t seen=0;};
    static unsigned ringOf(const GpuJob *job) {return job->rank==GpuJob::Rest?A830Rings::Low:A830Rings::High;}
    GpuSpin completion_;
    GpuJobList pending_;                               /* the line */
    Lane lanes_[A830Rings::Count];                     /* under completion_, as the next one */
    GpuJobList done_;
    uint32_t desktop_=0,rest_=0;                       /* the desktop's jobs in the line and on its ring; the rest's on theirs */
    uint64_t desktop_at_=0;                            /* when the desktop's last job was done: it may have waited long */
    uint64_t placed_=0;                                /* jobs put on the rings */
    bool halted_=false;
    uint32_t words_[MaxIbs*(4+NativeAdrenoRingBetweenWords)]{};
    bool runnable(GpuJob *);
    bool restMayGo(bool *in_turn) const;
    void hurry(GpuJob *);
    IOReturn emit(GpuJob *);
    void finish(GpuJob *,const Lane &);
};
#endif

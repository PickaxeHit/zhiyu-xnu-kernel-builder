/* SPDX-License-Identifier: MIT */
#ifndef A830_RINGS_H
#define A830_RINGS_H
#include "GpuPlatform.h"
#include "NativeAdrenoGpuContext.h"
#include "NativeAdrenoRing.h"

/* The desktop's ring, everybody else's, and which of them the CP runs (Linux a8xx_preempt.c and a6xx_preempt.h, KGSL
 * adreno_gen8_preempt.c). The CP has one set of ring registers. For a switch it keeps the ring it leaves in that ring's record and
 * takes the other from its own. It leaves High only between jobs, Low wherever it can. Nobody writes the write pointer during a
 * switch, and afterwards only the ring the CP runs then. */
class A830Rings final {
public:
    enum : unsigned {High,Low,Count};
    /* When High always has work, Low waits so long and then has the CP for so long. Asked back at once instead, the CP could leave before it
     * did anything. */
    static constexpr uint64_t PatienceNs=100000000,TurnNs=2000000;
    static constexpr uint64_t SwitchNs=10000000000;    /* a switch that takes longer never ends (a8xx_preempt_trigger's timer) */

    /* buffers: NativeAdrenoGpuContext's. ttbr0: what its context bank has. */
    IOReturn attach(const NativeAdrenoRingIo &,const NativeAdrenoGpuBuffer *buffers,uint64_t ttbr0);
    /* Before every start of the CP: both rings are empty, and it begins with High. */
    void restart();
    /* No register is touched from here to restart(). */
    void stop() {GpuHeld held(lock_);stopped_=true;}
    /* While the GPU is stopped for a recovery: nothing of what it was doing stays in the records. */
    void wipe();
    /* Any context: ends a switch the CP is done with, gives it what is new in its ring and has it go to the other when that one's turn has
     * come. After every submission and every interrupt, and by whoever waits, should an interrupt get lost. */
    void look();

    NativeAdrenoRing &operator[](unsigned ring) {return ring_[ring];}
    unsigned current() const {return __atomic_load_n(&current_,__ATOMIC_ACQUIRE);}
    /* What is in flight, for those who decide about power: a switch is work, too, for it has registers read. */
    uint32_t submitted() const {return ring_[High].lastSubmitted()+ring_[Low].lastSubmitted();}
    uint32_t retired() const {return ring_[High].completed()+ring_[Low].completed()-__atomic_load_n(&switching_,__ATOMIC_ACQUIRE);}
    /* Only a recovery helps: a register did not take a write, or the CP does not finish a switch. */
    bool failed() const {return __atomic_load_n(&failed_,__ATOMIC_ACQUIRE);}
    /* Signed: the switch may have begun after now was read. */
    bool overdue(uint64_t now) const {
        return __atomic_load_n(&switching_,__ATOMIC_ACQUIRE) && int64_t(now-asked_)>=int64_t(a830NsToAbs(SwitchNs));
    }
    GpuTimes &switches() {return times_;}

private:
    struct Record;
    NativeAdrenoRing ring_[Count];
    NativeAdrenoRingIo io_{};
    Record *record_[Count]={};
    uint64_t record_iova_[Count]={},smmu_iova_=0;
    GpuSpin lock_;
    uint32_t current_=High,switching_=0;               /* under lock_, as all below */
    bool stopped_=false,failed_=false;
    uint64_t asked_=0;                                 /* when the switch began */
    uint64_t waiting_=0,low_until_=0;                  /* since when Low has waited for High; the end of its turn */
    A830Call *turn_over_=nullptr;
    GpuTimes times_;                                   /* from asking the CP to switch until that was seen to be done */
    /* The CP can be done with a submission before its number is out. */
    bool busy(unsigned ring) const {return int32_t(ring_[ring].lastSubmitted()-ring_[ring].completed())>0;}
    bool turn();
    IOReturn leave();
    bool arrived();
};
#endif

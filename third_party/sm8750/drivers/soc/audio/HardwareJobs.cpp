// SPDX-License-Identifier: BSD-2-Clause-Patent
// Only slow board hardware operations run here. GPR and PCM stay on the audio worker.
#include <kern/thread_call.h>
#include "AudioSequence.h"
#include "HardwareJobs.h"
namespace erhai {
namespace {
thread_call_t work;
IOLock *lock;
void (*notifyLocked)();
HardwareAction pending;
void *owner;
bool done;
int result;
void execute(thread_call_param_t,thread_call_param_t) {
    IOLockLock(lock);
    HardwareAction action=pending;
    void *context=owner;
    IOLockUnlock(lock);
    int rc=action(context);
    IOLockLock(lock);
    result=rc; done=true;
    notifyLocked();
    IOLockUnlock(lock);
}
}
bool initializeHardwareJobs(IOLock *sharedLock,void (*notify)()) {
    lock=sharedLock; notifyLocked=notify;
    work=thread_call_allocate_with_options(execute,nullptr,THREAD_CALL_PRIORITY_KERNEL,THREAD_CALL_OPTIONS_ONCE);
    return work!=nullptr;
}
bool hasHardwareAction(HardwareAction action) {
    IOLockLock(lock);
    bool ours=pending==action;
    IOLockUnlock(lock);
    return ours;
}
int runHardwareAction(HardwareAction action,void *context) {
    // Allocation failure leaves the existing output-only synchronous path available.
    if(!work) return action(context);
    IOLockLock(lock);
    if(pending) {
        int rc=ArLocalPending;
        if(pending==action && done) { rc=result; pending=nullptr; done=false; }
        IOLockUnlock(lock);
        return rc;
    }
    pending=action; owner=context; done=false;
    IOLockUnlock(lock);
    thread_call_enter(work);
    return ArLocalPending;
}
}

// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "ChargerService.h"
#include "KeyboardUart.h"
#include <IOKit/IOService.h>
#include <IOKit/IOMessage.h>
#include <IOKit/IOLocks.h>
#include <libkern/c++/OSBoolean.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSString.h>
namespace erhaicharger {
namespace {
// The publisher installs this immutable dictionary before registering its IOService.
constexpr char property[]="ErhaiChargerServiceState";
IOLock *lock;
IOService *pending,*provider;
IONotifier *matching,*interest;
uint64_t changes,handled;
void changed() {
    __atomic_add_fetch(&changes,1,__ATOMIC_RELEASE);
    erhaiuart::notify();
}
bool found(void *,void *,IOService *service,IONotifier *) {
    service->retain();
    IOLockLock(lock);
    IOService *old=pending;pending=service;
    IOLockUnlock(lock);
    if(old)old->release();
    changed();
    return true;
}
IOReturn update(void *,void *,UInt32 type,IOService *,void *,vm_size_t) {
    if(type==kIOMessageServicePropertyChange || type==kIOMessageServiceIsTerminated)changed();
    return kIOReturnSuccess;
}
State readState() {
    State state={};
    if(!provider || !interest || provider->isInactive())return state;
    OSObject *object=provider->copyProperty(property);
    if(auto *d=OSDynamicCast(OSDictionary,object)){
        auto *ready=OSDynamicCast(OSBoolean,d->getObject("Ready"));
        auto *sequence=OSDynamicCast(OSNumber,d->getObject("StateSequence"));
        auto *gen=OSDynamicCast(OSNumber,d->getObject("ChargerGeneration"));
        auto *time=OSDynamicCast(OSNumber,d->getObject("UptimeMS"));
        if(ready && sequence && gen && time)
            state={ready==kOSBooleanTrue,sequence->unsigned32BitValue(),gen->unsigned32BitValue(),time->unsigned64BitValue()};
    }
    if(object)object->release();
    return state;
}
}
bool subscribe() {
    lock=IOLockAlloc();
    if(!lock)return false;
    OSDictionary *dict=OSDictionary::withCapacity(1);
    OSString *name=OSString::withCString(property);
    if(dict && name && dict->setObject(gIOPropertyExistsMatchKey,name))
        matching=IOService::addMatchingNotification(gIOFirstPublishNotification,dict,found,nullptr);
    if(name)name->release();
    if(dict)dict->release();
    if(!matching){IOLockFree(lock);lock=nullptr;}
    return matching!=nullptr;
}
bool refresh(State &state) {
    const uint64_t now=__atomic_load_n(&changes,__ATOMIC_ACQUIRE);
    if(now==handled)return false;
    handled=now;
    IOLockLock(lock);
    IOService *next=pending;pending=nullptr;
    IOLockUnlock(lock);
    bool replaced=next && next!=provider;
    if(replaced){
        if(interest){interest->remove();interest=nullptr;}
        if(provider)provider->release();
        provider=next;
        interest=provider->registerInterest(gIOGeneralInterest,update,nullptr);
    } else if(next)next->release();
    // Read after registering interest to cover transitions during matching.
    State latest=readState();
    if(!replaced && latest==state)return false;
    state=latest;
    return true;
}
bool stillReady(const State &state) {
    return state.ready && state==readState();
}
}

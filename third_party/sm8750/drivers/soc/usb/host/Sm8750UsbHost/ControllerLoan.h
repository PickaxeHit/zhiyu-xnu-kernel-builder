// SPDX-License-Identifier: BSD-2-Clause-Patent
// Copyright (c) 2026 Leo Zhang. A loan's budget starts BEFORE changing roles.
#pragma once
#include <stdint.h>
namespace sm8750usbhost {
enum class LoanPhase:uint8_t { idle, starting, host, returning, device, held };
enum class LoanEnd:uint8_t { none, timeout, unplug, role, failure };
struct ControllerLoan {
  LoanPhase phase=LoanPhase::idle;
  uint64_t deadline=0;
  LoanEnd endReason=LoanEnd::none;
  bool diagnostic=false,sawDevice=false,latched=false;
  bool begin(uint64_t now,uint32_t budgetMs,bool test) {
    if((test && (!budgetMs || budgetMs>3600000)) || latched || (phase!=LoanPhase::idle && phase!=LoanPhase::device))return false;
    diagnostic=test;deadline=test ? now+budgetMs : 0;endReason=LoanEnd::none;sawDevice=false;latched=true;phase=LoanPhase::starting;return true;
  }
  void started() {if(phase==LoanPhase::starting)phase=LoanPhase::host;}
  // connected and hostRole: the port as the session holds it (PortRole.h PortSession), which a status in flight leaves standing.
  LoanEnd end(uint64_t now,bool connected,bool hostRole,bool devicePresent) {
    if(phase!=LoanPhase::starting && phase!=LoanPhase::host)return LoanEnd::none;
    LoanEnd e=LoanEnd::none;
    if(deadline && now>=deadline)e=LoanEnd::timeout;
    else if(diagnostic) {if(devicePresent)sawDevice=true;e=sawDevice&&!devicePresent?LoanEnd::unplug:LoanEnd::none;}
    else if(!connected)e=LoanEnd::unplug;
    else if(!hostRole)e=LoanEnd::role;
    if(e!=LoanEnd::none)endReason=e;
    return e;
  }
  bool returning() {
    if(phase!=LoanPhase::starting && phase!=LoanPhase::host)return false;
    phase=LoanPhase::returning;return true;
  }
  void returned(bool stopped,bool deviceRole,bool reclaimed) {
    phase=stopped&&deviceRole&&reclaimed?LoanPhase::device:LoanPhase::held;deadline=0;
    if(phase==LoanPhase::device && endReason==LoanEnd::role)latched=false;
  }
  void disconnected() {if(phase==LoanPhase::device || phase==LoanPhase::idle)latched=false;}
};
inline const char *loanEndName(LoanEnd e) {
  switch(e) {case LoanEnd::timeout:return "deadline";case LoanEnd::unplug:return "unplug";
    case LoanEnd::role:return "role";case LoanEnd::failure:return "failure";default:return "none";}
}
// Whether a loan's end bars its connection from another loan until the partner goes away (RoleSwitch::failedThisConnection): an
// unplug is the partner gone, and a data-role swap may swap back on the same connection (ucsi.c ucsi_partner_change).
inline bool loanEndBars(LoanEnd e) { return e != LoanEnd::unplug && e != LoanEnd::role; }
} // namespace sm8750usbhost

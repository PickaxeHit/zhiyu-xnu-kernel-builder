// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "ControllerLoan.h"
#include <cassert>
using namespace sm8750usbhost;
int main() {
    ControllerLoan c;
    assert(c.begin(100, 0, false)); c.started();
    assert(!c.deadline);
    assert(c.end(864000000, true, true, true)==LoanEnd::none);
    assert(c.end(864000001, false, true, false)==LoanEnd::unplug);
    assert(c.returning()); c.returned(true,true,true);
    assert(!c.begin(0,0,false)); c.disconnected();
    assert(c.begin(0,3600000,false)); c.started();
    assert(c.end(3600001,true,true,true)==LoanEnd::none);
    assert(c.end(3600001,true,false,true)==LoanEnd::role);
    assert(c.returning()); c.returned(true,true,true);
    assert(c.begin(3600002,0,false)); c.started(); // a role swap that returned cleanly allows another loan on the same connection
    assert(c.end(3600003,true,false,true)==LoanEnd::role);
    assert(c.returning()); c.returned(false,true,true); // failed return stays held even after a role swap
    assert(c.phase==LoanPhase::held && !c.begin(3600004,0,false));
    c.disconnected(); assert(!c.begin(3600005,0,false));
    assert(!loanEndBars(LoanEnd::unplug) && !loanEndBars(LoanEnd::role) && loanEndBars(LoanEnd::timeout) && loanEndBars(LoanEnd::failure));
    ControllerLoan test;
    assert(!test.begin(0,0,true)); assert(test.begin(100,1000,true)); test.started();
    assert(test.end(1099,false,false,false)==LoanEnd::none);
    assert(test.end(1100,false,false,false)==LoanEnd::timeout);
    assert(test.returning()); test.returned(false,true,true);
    test.disconnected(); assert(!test.begin(0,1000,true));
}

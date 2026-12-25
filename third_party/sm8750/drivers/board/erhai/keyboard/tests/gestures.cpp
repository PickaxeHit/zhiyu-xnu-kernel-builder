// SPDX-License-Identifier: GPL-2.0-only
// Replay the cover gesture scenarios at the new boundary: WindowServer needs
// individual trajectories through taps, clicks, pinches and swipes.
#include "../TrackpadMT.h"
#include <cassert>
#include <cstdio>
#include <initializer_list>

struct Replay {
    erhaiwire::Contacts raw{}, last{};
    erhaimt::InputReport report{};
    void frame(unsigned count, int x, int y, int span, unsigned ms, unsigned button=0) {
        uint8_t p[27]={};
        for(unsigned i=0;i<5;++i) {
            int px=x+int(i)*span;
            p[5*i]=uint8_t(i<<4)|(i<count?2:0);
            p[5*i+1]=px;p[5*i+2]=px>>8;p[5*i+3]=y;p[5*i+4]=y>>8;
        }
        p[25]=5;p[26]=button;
        assert(raw.update(p,sizeof(p),[&](const auto &now) {
            report.encode(last,now,erhaimt::surface,ms);
            last=now;
        }));
    }
    void contacts(unsigned n, unsigned phase, bool click=false) const {
        assert(report.bytes[0]==2 && report.bytes[1]==click);
        assert(report.length==12+9*n);
        for(unsigned i=0;i<n;++i) {
            assert((report.bytes[15+9*i]>>5)==phase);
            assert((report.bytes[20+9*i]&15)==i+1);
        }
    }
};
int main() {
    Replay g;
    for (unsigned fingers : {1u,2u}) {
        g.frame(fingers,500,500,200,10);g.contacts(fingers,3);
        g.frame(0,500,500,200,100);g.contacts(fingers,7);
        assert(!g.raw.occupied());
    }
    g.frame(2,500,500,200,200);g.contacts(2,3);
    g.frame(2,500,650,200,250);g.contacts(2,4);
    assert(g.raw.slots[0].y==650 && g.raw.slots[1].y==650);
    g.frame(2,400,650,400,300);g.contacts(2,4);
    assert(g.raw.slots[0].x==400 && g.raw.slots[1].x==800);
    g.frame(2,400,650,500,350,1);g.contacts(2,4,true);
    assert(g.raw.slots[0].x==400 && g.raw.slots[1].x==900);
    g.frame(0,0,0,0,400);g.contacts(2,7);
    for(unsigned fingers : {3u,4u}) for(unsigned direction=0;direction<4;++direction) {
        g.frame(fingers,700,700,100,1000);g.contacts(fingers,3);
        int x=700+(direction==0?-400:direction==1?400:0);
        int y=700+(direction==2?-400:direction==3?400:0);
        g.frame(fingers,x,y,100,1100);g.contacts(fingers,4);
        for(unsigned i=0;i<fingers;++i) {
            assert(g.last.slots[i].x==x+100*i);
            assert(g.last.slots[i].y==y);
        }
        g.frame(0,0,0,0,1150);g.contacts(fingers,7);
    }
    g.frame(4,400,500,300,1200);g.contacts(4,3);
    g.frame(4,700,500,100,1250);g.contacts(4,4);
    assert(g.raw.slots[3].x-g.raw.slots[0].x==300);
    g.frame(0,0,0,0,1300);g.contacts(4,7);
    assert(!g.raw.occupied());
    // A button-only drag ending at a session boundary must also release.
    g.frame(0,0,0,0,1400,2);g.contacts(0,0,true);
    assert(g.raw.occupied() && g.raw.buttons==2);
    auto released=g.raw.released();
    assert(!released.occupied() && !released.buttons);
    puts("native gesture trajectories PASS");
}

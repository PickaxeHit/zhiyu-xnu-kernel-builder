// SPDX-License-Identifier: BSD-2-Clause-Patent
// Adapted from UniXNU/UniXNU-sheng c8f92b208068eeaa4cd2b0f592671f04ee70076e,
// package/AudioProbe.cpp (Qualcomm SoundWire v2 transactions).
// SM8750 hardware specification: linux-sm8750 658c139dd9f3f51acd019545febb65f7a7956be2,
// drivers/soundwire/qcom.c and the WCD9390 SDW port configuration.
#include "SoundWire.h"
#include "ErhaiMicBoard.h"

namespace erhai {
namespace {
constexpr unsigned fifoStatus=0x5050, irqStatus=0x5000, irqClear=0x5008;
constexpr unsigned transactionErrors=(1u<<4)|(1u<<5)|(1u<<6)|(1u<<7)|(1u<<9)|(1u<<19);
constexpr unsigned broadcastDone=1u<<10;
constexpr unsigned frameControl=0x0f; // 50 rows, 16 columns
unsigned nextCommand(unsigned &last) {
    if (++last == 15) last = 0;
    return last;
}
bool waitBits(const Mmio &io, unsigned off, unsigned mask, unsigned value, unsigned timeoutMs) {
    const uint64_t until=nowMs()+timeoutMs;
    do {
        if ((io.read(off)&mask)==value) return true;
        IODelay(20);
    } while (nowMs()<until);
    return false;
}
uint64_t deviceId(const Mmio &m, unsigned i) {
    const uint32_t a=m.read(0x530+8*i), b=m.read(0x534+8*i);
    return (uint64_t(__builtin_bswap32(a))<<16) | __builtin_bswap16(uint16_t(b));
}
}
bool SoundWire::start(unsigned expectedUid) {
    slave=readId=writeId=0;
    identifier=0;
    version=master.read(0);
    if ((version>>24)!=2) return false;
    master.write(8,1); // COMP_SW_RESET, self clearing
    IOSleep(1);
    master.write(0x101c,frameControl);
    master.write(0x500,1);
    master.write(0x1048,(master.read(0x1048)&~(31u<<17))|(31u<<17));
    master.write(0x018,1); // CPU execution environment
    master.write(0x5060,1);
    master.write(0x314,7u|(1u<<31));
    master.write(4,1);
    master.write(4,2);
    master.write(irqClear,~0u);
    // This client polls the latched status; it does not register a GIC handler.
    master.write(0x5004,broadcastDone|transactionErrors);
    master.write(4,3);
    if (!waitBits(master,0x5064,1,1,100)) return false;
    writeDepth=(master.read(0x100)>>10)&31;
    if (!writeDepth) return false;
    const uint64_t until=nowMs()+2000;
    do {
        const unsigned devices=master.read(0x1090);
        for (unsigned n=1;n<=11;++n) {
            const unsigned state=(devices>>(2*n))&3;
            if (state!=1 && state!=2) continue;
            identifier=deviceId(master,n);
            if (((identifier>>40)&15)==expectedUid &&
                uint16_t(identifier>>24)==micboard::manufacturer &&
                uint16_t(identifier>>8)==micboard::part) {
                slave=n;
                return true;
            }
        }
        IOSleep(1);
    } while (nowMs()<until);
    return false;
}
bool SoundWire::fifoRoom() {
    const uint64_t until=nowMs()+100;
    do {
        lastIrq=master.read(irqStatus);
        if (lastIrq&transactionErrors) return false;
        if (((master.read(fifoStatus)>>8)&31)<writeDepth) return true;
        IODelay(20);
    } while (nowMs()<until);
    return false;
}
bool SoundWire::command(unsigned target,unsigned id,unsigned reg,unsigned data,bool isRead) {
    lastRegister=reg;
    if (!fifoRoom()) return false;
    const uint32_t packet=(data<<24)|(target<<20)|(id<<16)|reg;
    master.write(isRead?0x5024:0x5020,packet);
    return true;
}
bool SoundWire::write(unsigned reg,uint8_t value) {
    return command(slave,nextCommand(writeId),reg,value,false);
}
bool SoundWire::read(unsigned reg,uint8_t &value) {
    const unsigned id=nextCommand(readId);
    if (!command(slave,id,reg,1,true)) return false;
    const uint64_t until=nowMs()+100;
    do {
        lastIrq=master.read(irqStatus);
        if (lastIrq&transactionErrors) return false;
        if ((master.read(fifoStatus)>>16)&31) {
            const unsigned answer=master.read(0x5040);
            if (((answer>>8)&15)!=id) return false;
            lastResponse=value=uint8_t(answer);
            return true;
        }
        IODelay(20);
    } while (nowMs()<until);
    return false;
}
bool SoundWire::verify(unsigned reg,unsigned mask,unsigned value) {
    uint8_t actual;
    return read(reg,actual) && (actual&mask)==(value&mask);
}
bool SoundWire::update(unsigned reg,unsigned mask,unsigned value) {
    uint8_t current;
    if (!read(reg,current)) return false;
    const uint8_t desired=(current&~mask)|(value&mask);
    return current==desired || write(reg,desired);
}
bool SoundWire::switchBank(unsigned bank) {
    const unsigned bit=broadcastDone;
    master.write(0x101c+0x40*bank,frameControl);
    master.write(irqClear,bit);
    if (!command(15,15,0x60+0x10*bank,frameControl,false)) return false;
    if (!waitBits(master,irqStatus,bit,bit,100)) return false;
    master.write(irqClear,bit);
    return waitBits(master,0x104c,1,bank,100);
}
bool SoundWire::dataBank(unsigned bank,unsigned mask) {
    // WCD9390's four analog ADCs share slave DP1. The board maps DP1 to a master DIN.
    constexpr unsigned slavePort=1;
    const unsigned port=micboard::tx_port_mapping[slavePort-1], i=port-1;
    const unsigned slaveBase=0x100*slavePort, b=0x10*bank;
    const unsigned masterBase=0x1124+0x100*i, mb=0x40*bank;
    const unsigned interval=micboard::tx_sample_interval[i], lane=micboard::tx_lane[i];
    if (!write(0xe0+b,1) || !write(slaveBase+0x22+b,interval) ||
        !write(slaveBase+0x24+b,micboard::tx_offset1[i]) ||
        !write(slaveBase+0x28+b,lane) || !write(slaveBase+0x20+b,mask)) return false;
    const unsigned config=(mask<<24)|(micboard::tx_offset2[i]<<16)|(micboard::tx_offset1[i]<<8)|interval;
    master.write(masterBase+mb,config);
    master.write(masterBase+4+mb,lane);
    master.write(masterBase+16+mb,0xf0); // hstop=15/hstart=0, unconstrained in board DT
    return master.read(masterBase+mb)==config && verify(slaveBase+0x20+b,255,mask);
}
bool SoundWire::stream(bool enable) {
    unsigned mask=0;
    for (auto path:micboard::paths) mask|=1u<<(path.adc-1);
    constexpr unsigned sp=0x100;
    const unsigned port=micboard::tx_port_mapping[0];
    unsigned bank=1^(master.read(0x104c)&1);
    if (enable) {
        // One bit per sample on the PDM bus. The downstream codec DMA carries S16 PCM.
        master.write(0x112c+0x100*(port-1),0);
        if (!update(sp+2,15,0) || !write(sp+3,0) || !dataBank(bank,0) || !switchBank(bank)) return false;
        // WCD9390 DP1 has the simple channel-prepare state machine.
        bank^=1;
    }
    return dataBank(bank,enable?mask:0) && switchBank(bank);
}
}

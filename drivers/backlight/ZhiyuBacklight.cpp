// SPDX-License-Identifier: BSD-2-Clause-Patent
// Native dual-AW99706 backlight driver for Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu).
// Hardware verified against lenovo-zhiyu.dts & aw99706.c:
//   - Master AW99706 (0x76): QUP2 SE2 (i2c10), TLMM GPIO 8 (SDA), GPIO 9 (SCL), HWEN GPIO 88
//   - Slave  AW99706 (0x76): QUP2 SE0 (i2c8),  TLMM GPIO 0 (SDA), GPIO 1 (SCL), shares HWEN GPIO 88
// Exposes the ErhaiBacklight service contract so NativeGopDisplay + CoreBrightness brightness slider
// and display sleep/wake work natively without userspace daemons.
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOService.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <libkern/c++/OSBoolean.h>
#include <libkern/c++/OSData.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSSymbol.h>
#include <pexpert/pexpert.h>
#include <sys/errno.h>
#include <sys/sysctl.h>
#include "Sm8750BitI2c.h"
#include "Aw99706Logic.h"

SYSCTL_DECL(_machdep);

namespace {
using sm8750i2c::BitI2c;
using sm8750i2c::I2c;
using zhiyubacklight::LampState;

constexpr uint64_t kTlmm = 0x0f100000ULL;
constexpr uint8_t kAddress = 0x76u;
// [0] Master (qup2_se2 / i2c10): GPIO 8 SDA, GPIO 9 SCL
// [1] Slave  (qup2_se0 / i2c8):  GPIO 0 SDA, GPIO 1 SCL
constexpr unsigned kPins[2][2] = {{8u, 9u}, {0u, 1u}};
constexpr unsigned kHwenGpio = 88u;
constexpr uint16_t kMinCode = zhiyubacklight::kDefaultMinBrightness; // 41
constexpr uint16_t kMaxCode = zhiyubacklight::kMaxBrightness;        // 4095
constexpr uint32_t kMinNitsFixed = 2u << 16;    // 2.0 nits (16.16)
constexpr uint32_t kMidNitsFixed = 200u << 16;  // 200.0 nits (16.16)
constexpr uint32_t kMaxNitsFixed = 600u << 16;  // 600.0 nits (16.16)

void delayUs(void *, unsigned us)
{
    uint64_t interval = 0;
    nanoseconds_to_absolutetime(uint64_t(us) * 1000ULL, &interval);
    const uint64_t start = mach_absolute_time();
    while (mach_absolute_time() - start < interval) asm volatile("yield");
}

struct Pin {
    IOMemoryMap *map = nullptr;
    volatile uint32_t *regs = nullptr;
    uint32_t original = 0, output = 0, released = 0;
    bool owned = false;

    void write(unsigned word, uint32_t value)
    {
        regs[word] = value;
        __builtin_arm_dsb(0xf);
    }
    bool acquire(unsigned number)
    {
        IODeviceMemory *memory = IODeviceMemory::withRange(kTlmm + number * 0x1000ULL, 4096);
        if (!memory) return false;
        map = memory->map(kIOMapAnywhere | kIOMapInhibitCache);
        memory->release();
        if (!map) return false;
        regs = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress());
        original = regs[0];
        output = regs[1] & 2u;
        // Skip eGPIO pins not AP-enabled.
        if ((original & (1u << 11)) && !(original & (1u << 12))) {
            OSSafeReleaseNULL(map);
            regs = nullptr;
            return false;
        }
        released = (original & ~0x23fu) | 3u;
        owned = true;
        return true;
    }
    void mux()
    {
        if (!owned) return;
        write(1, 0);
        write(0, released);
    }
    void restore()
    {
        if (!owned) return;
        write(0, released);
        write(1, output);
        write(0, original);
    }
    void line(bool high) { write(0, high ? released : (released | (1u << 9))); }
    bool high() const { return regs[1] & 1u; }
    void close()
    {
        if (owned) {
            restore();
            owned = false;
        }
        OSSafeReleaseNULL(map);
        regs = nullptr;
    }
};

struct AwBus {
    Pin sda, scl;
    BitI2c bus;
    bool muxed = false;

    bool acquire(unsigned idx)
    {
        if (!sda.acquire(kPins[idx][0]) || !scl.acquire(kPins[idx][1])) return false;
        bus.configure({this,
                       [](void *ctx, bool high) { static_cast<AwBus *>(ctx)->sda.line(high); },
                       [](void *ctx, bool high) { static_cast<AwBus *>(ctx)->scl.line(high); },
                       [](void *ctx) { return static_cast<AwBus *>(ctx)->sda.high(); },
                       [](void *ctx) { return static_cast<AwBus *>(ctx)->scl.high(); },
                       delayUs},
                      5, 2000);
        return true;
    }
    void ensureMuxed()
    {
        if (muxed) return;
        sda.mux();
        scl.mux();
        muxed = true;
        delayUs(nullptr, 12);
    }
    void finishBurst()
    {
        if (!muxed) return;
        sda.restore();
        scl.restore();
        muxed = false;
    }
    void close()
    {
        finishBurst();
        scl.close();
        sda.close();
    }
    bool write(uint8_t reg, uint8_t value)
    {
        ensureMuxed();
        const uint8_t tx[] = {reg, value};
        return bus.write(kAddress, tx, sizeof(tx)) == I2c::ok;
    }
    bool read(uint8_t reg, uint8_t &value)
    {
        ensureMuxed();
        return bus.writeRead(kAddress, &reg, 1, &value, 1) == I2c::ok;
    }
};

struct DualAwIo {
    AwBus *buses;
    ~DualAwIo() { finishBurst(); }
    void finishBurst()
    {
        buses[0].finishBurst();
        buses[1].finishBurst();
    }
    bool read(unsigned chip, uint8_t reg, uint8_t &val) { return buses[chip].read(reg, val); }
    bool write(unsigned chip, uint8_t reg, uint8_t val) { return buses[chip].write(reg, val); }
    void setHwen(bool) {}
};

uint32_t milli(uint32_t fixed) { return (uint64_t(fixed) * 1000ULL + 32768ULL) >> 16; }

uint16_t nitsFixedToCode(uint32_t nitsFixed)
{
    if (nitsFixed <= kMinNitsFixed) return kMinCode;
    if (nitsFixed >= kMaxNitsFixed) return kMaxCode;
    const uint64_t num = uint64_t(nitsFixed - kMinNitsFixed) * uint64_t(kMaxCode - kMinCode);
    const uint64_t den = uint64_t(kMaxNitsFixed - kMinNitsFixed);
    return uint16_t(kMinCode + (num + den / 2) / den);
}

uint32_t codeToNitsFixed(uint16_t code)
{
    if (code == 0) return 0;
    if (code <= kMinCode) return kMinNitsFixed;
    if (code >= kMaxCode) return kMaxNitsFixed;
    const uint64_t num = uint64_t(code - kMinCode) * uint64_t(kMaxNitsFixed - kMinNitsFixed);
    const uint64_t den = uint64_t(kMaxCode - kMinCode);
    return uint32_t(kMinNitsFixed + (num + den / 2) / den);
}

class NativeProperties {
  public:
    explicit NativeProperties(IOService &service) : service_(service), fields_(OSDictionary::withCapacity(6)) {}
    ~NativeProperties() { OSSafeReleaseNULL(fields_); }

    bool range(const char *key, uint32_t min, uint32_t max, uint32_t value)
    {
        OSDictionary *range = OSDictionary::withCapacity(3);
        const bool ok = fields_ && range && put(range, "min", min) && put(range, "max", max) &&
                        put(range, "value", value) && fields_->setObject(key, range);
        OSSafeReleaseNULL(range);
        return ok;
    }
    bool number(const char *key, uint32_t value) { return put(fields_, key, value); }
    bool scalar(const char *key, uint32_t value) { return service_.setProperty(key, uint64_t(value), 32); }
    bool data(const char *key, const void *bytes, unsigned size)
    {
        OSData *d = OSData::withBytes(bytes, size);
        const bool ok = d && service_.setProperty(key, d);
        OSSafeReleaseNULL(d);
        return ok;
    }
    bool commit(const char *key) { return fields_ && service_.setProperty(key, fields_); }

  private:
    static bool put(OSDictionary *dict, const char *key, uint32_t value)
    {
        OSNumber *n = OSNumber::withNumber(uint64_t(value), 32);
        const bool ok = dict && n && dict->setObject(key, n);
        OSSafeReleaseNULL(n);
        return ok;
    }
    IOService &service_;
    OSDictionary *fields_;
};

} // namespace

class ZhiyuBacklight;
static ZhiyuBacklight *volatile gBacklight = nullptr;
static struct sysctl_oid gBacklightOid;
static bool gBacklightOidRegistered = false;

class ZhiyuBacklight : public IOService {
    OSDeclareDefaultStructors(ZhiyuBacklight)
    AwBus buses[2];
    bool hasSlave = false;
    IOLock *stateLock = nullptr;
    IOLock *hwLock = nullptr;
    bool workerRunning = false;
    bool workerStop = false;
    bool workerDone = false;
    bool pmJoined = false;
    zhiyubacklight::PolicyState policy{};
    uint64_t failures = 0;

    static void workerEntry(void *self, wait_result_t);
    void workerLoop();
    bool publish(uint16_t code, bool calibration);
    bool recordReadback(const LampState rb[2], bool ok, uint16_t code, bool on, uint64_t seq);
    bool syncNow(LampState rb[2], bool *okOut = nullptr, bool onlyIfPending = false);
    IOReturn requestCode(uint32_t code, bool sync);
    IOReturn requestPower(bool on, bool sync);
    void shutdown();

  public:
    bool start(IOService *provider) override;
    void stop(IOService *provider) override;
    void free() override;
    IOReturn setPowerState(unsigned long powerStateOrdinal, IOService *whatDevice) override;
    using IOService::callPlatformFunction;
    IOReturn callPlatformFunction(const OSSymbol *name, bool wait, void *p1, void *p2, void *p3, void *p4) override;
    int handleSysctl(struct sysctl_oid *oidp, struct sysctl_req *req);
};

OSDefineMetaClassAndStructors(ZhiyuBacklight, IOService)

static int zhiyuBacklightSysctl(struct sysctl_oid *oidp, void *, int, struct sysctl_req *req)
{
    ZhiyuBacklight *bl = __atomic_load_n(&gBacklight, __ATOMIC_ACQUIRE);
    if (!bl) return ENXIO;
    return bl->handleSysctl(oidp, req);
}

int ZhiyuBacklight::handleSysctl(struct sysctl_oid *oidp, struct sysctl_req *req)
{
    IOLockLock(stateLock);
    int val = policy.wantOn() ? int(policy.wantCode()) : 0;
    IOLockUnlock(stateLock);
    const int err = sysctl_handle_int(oidp, &val, 0, req);
    if (err || !req->newptr) return err;
    if (val < int(kMinCode)) val = int(kMinCode);
    if (val > int(kMaxCode)) val = int(kMaxCode);
    const IOReturn rc = requestCode(uint32_t(val), true);
    return rc == kIOReturnSuccess ? 0 : EIO;
}

bool ZhiyuBacklight::publish(uint16_t code, bool calibration)
{
    const uint32_t nits = codeToNitsFixed(code);
    NativeProperties params(*this);
    if (!params.range("brightness", kMinCode, kMaxCode, code) ||
        !params.range("BrightnessMilliNits", milli(kMinNitsFixed), milli(kMaxNitsFixed), milli(nits)) ||
        !params.commit("IODisplayParameters"))
        return false;
    if (!calibration) return true;
    const uint32_t table[] = {kMinNitsFixed, kMidNitsFixed, kMaxNitsFixed};
    NativeProperties props(*this);
    return props.number("lMinProduct", table[0]) && props.number("lMidProduct", table[1]) &&
           props.number("lMaxProduct", table[2]) && props.number("lMinPanel", table[0]) &&
           props.number("lMidPanel", table[1]) && props.number("lMaxPanel", table[2]) &&
           props.commit("backlight-calibration-parameters") &&
           props.data("backlight-marketing-table", table, sizeof(table)) &&
           props.data("LmaxProduct", &table[2], sizeof(table[2])) &&
           props.scalar("LminProduct", (table[0] + 32768) >> 16) &&
           props.scalar("LmidProduct", (table[1] + 32768) >> 16) &&
           setProperty("backlight-control", true);
}

bool ZhiyuBacklight::recordReadback(const LampState rb[2], bool ok, uint16_t code, bool on, uint64_t seq)
{
    setProperty("zhiyu-primary-code", uint64_t(rb[0].code), 32);
    setProperty("zhiyu-primary-control", uint64_t(rb[0].cfgD), 32);
    setProperty("zhiyu-primary-cfg2", uint64_t(rb[0].cfg2), 32);
    if (hasSlave) {
        setProperty("zhiyu-secondary-code", uint64_t(rb[1].code), 32);
        setProperty("zhiyu-secondary-control", uint64_t(rb[1].cfgD), 32);
        setProperty("zhiyu-secondary-cfg2", uint64_t(rb[1].cfg2), 32);
    }
    const bool done = ok && publish(on ? code : 0, false);
    if (!done) {
        IOLockLock(stateLock);
        const uint64_t errs = ++failures;
        IOLockUnlock(stateLock);
        setProperty("zhiyu-backlight-errors", errs, 64);
    }
    setProperty("zhiyu-backlight-applied", done);
    setProperty("zhiyu-backlight-request", seq, 64);
    return done;
}

bool ZhiyuBacklight::syncNow(LampState rb[2], bool *okOut, bool onlyIfPending)
{
    IOLockLock(hwLock);
    for (;;) {
        IOLockLock(stateLock);
        const bool stop = workerStop || !policy.ready;
        const bool pending = policy.seq != policy.appliedSeq;
        const uint16_t code = policy.wantCode();
        const bool on = policy.wantOn();
        const uint64_t seq = policy.seq;
        IOLockUnlock(stateLock);
        if (stop || (onlyIfPending && !pending)) {
            IOLockUnlock(hwLock);
            if (okOut) *okOut = true;
            return true;
        }
        DualAwIo io{buses};
        const bool ok = zhiyubacklight::applyBrightness(io, code, on, hasSlave, rb);
        io.finishBurst();
        const bool done = recordReadback(rb, ok, code, on, seq);
        IOLockLock(stateLock);
        policy.appliedSeq = seq;
        policy.appliedOk = done;
        const bool more = !workerStop && policy.ready && policy.seq != policy.appliedSeq;
        IOLockUnlock(stateLock);
        if (!more) {
            IOLockUnlock(hwLock);
            if (okOut) *okOut = ok;
            return ok;
        }
    }
}

void ZhiyuBacklight::workerEntry(void *arg, wait_result_t)
{
    thread_set_thread_name(current_thread(), "ZhiyuBacklight");
    static_cast<ZhiyuBacklight *>(arg)->workerLoop();
}

void ZhiyuBacklight::workerLoop()
{
    for (;;) {
        IOLockLock(stateLock);
        while (!workerStop && (!policy.ready || policy.seq == policy.appliedSeq)) {
            IOLockSleep(stateLock, &policy, THREAD_UNINT);
        }
        if (workerStop) {
            workerDone = true;
            IOLockWakeup(stateLock, &workerDone, false);
            IOLockUnlock(stateLock);
            return;
        }
        IOLockUnlock(stateLock);
        LampState rb[2]{};
        (void)syncNow(rb, nullptr, true);
    }
}

IOReturn ZhiyuBacklight::requestCode(uint32_t code, bool sync)
{
    IOLockLock(stateLock);
    if (!policy.ready) {
        IOLockUnlock(stateLock);
        return kIOReturnNotReady;
    }
    const bool needsSync = policy.updateRequest(false, code, false, sync);
    if (needsSync && !sync) IOLockWakeup(stateLock, &policy, true);
    IOLockUnlock(stateLock);
    if (!sync || !needsSync) return kIOReturnSuccess;
    LampState rb[2]{};
    return syncNow(rb) ? kIOReturnSuccess : kIOReturnIOError;
}

IOReturn ZhiyuBacklight::requestPower(bool on, bool sync)
{
    IOLockLock(stateLock);
    if (!policy.ready) {
        IOLockUnlock(stateLock);
        return kIOReturnNotReady;
    }
    const bool needsSync = policy.updateRequest(true, 0, on, sync);
    if (needsSync && !sync) IOLockWakeup(stateLock, &policy, true);
    IOLockUnlock(stateLock);
    if (!sync || !needsSync) return kIOReturnSuccess;
    LampState rb[2]{};
    return syncNow(rb) ? kIOReturnSuccess : kIOReturnIOError;
}

IOReturn ZhiyuBacklight::setPowerState(unsigned long powerStateOrdinal, IOService *)
{
    const bool wake = powerStateOrdinal != 0;
    IOLockLock(stateLock);
    if (!policy.ready) {
        IOLockUnlock(stateLock);
        return kIOPMAckImplied;
    }
    policy.systemAwake = wake;
    ++policy.seq;
    IOLockUnlock(stateLock);
    LampState rb[2]{};
    bool ok = false;
    (void)syncNow(rb, &ok);
    IOLog("ZhiyuBacklight: power %s -> ok=%u master=%u slave=%u\n",
          wake ? "wake" : "sleep", unsigned(ok), unsigned(rb[0].code), unsigned(rb[1].code));
    return kIOPMAckImplied;
}

IOReturn ZhiyuBacklight::callPlatformFunction(const OSSymbol *name, bool wait, void *p1, void *p2, void *p3, void *p4)
{
    if (name && name->isEqualTo("ErhaiBacklightNits")) {
        const int32_t nits = int32_t(uintptr_t(p1));
        if (nits < 0) return kIOReturnBadArgument;
        return requestCode(nitsFixedToCode(uint32_t(nits)), false);
    }
    if (name && name->isEqualTo("ErhaiBacklightDisplay")) {
        return requestPower(uintptr_t(p1) != 0, p4 != nullptr);
    }
    if (name && name->isEqualTo("ErhaiBacklightStep")) {
        const intptr_t delta = reinterpret_cast<intptr_t>(p1);
        IOLockLock(stateLock);
        int next = int(policy.target) + int(delta * 256);
        IOLockUnlock(stateLock);
        if (next < int(kMinCode)) next = int(kMinCode);
        if (next > int(kMaxCode)) next = int(kMaxCode);
        return requestCode(uint32_t(next), false);
    }
    return IOService::callPlatformFunction(name, wait, p1, p2, p3, p4);
}

bool ZhiyuBacklight::start(IOService *provider)
{
    unsigned zhiyuEn = 0, legacyEn = 0;
    const bool okZ = PE_parse_boot_argn("zhiyu-backlight", &zhiyuEn, sizeof(zhiyuEn)) && zhiyuEn != 0;
    const bool okL = PE_parse_boot_argn("erhai-backlight", &legacyEn, sizeof(legacyEn)) && legacyEn == 2;
    if (!okZ && !okL) return false;
    if (!IOService::start(provider)) return false;

    stateLock = IOLockAlloc();
    hwLock = IOLockAlloc();
    if (!stateLock || !hwLock || !buses[0].acquire(0) || !buses[1].acquire(1)) {
        IOLog("ZhiyuBacklight: failed to acquire I2C GPIO pins (8/9 and 0/1)\n");
        shutdown();
        return false;
    }

    uint8_t masterId = 0, slaveId = 0;
    LampState s[2]{};
    {
        DualAwIo io{buses};
        const bool mOk = io.read(0u, zhiyubacklight::kRegChipId, masterId);
        const bool sOk = io.read(1u, zhiyubacklight::kRegChipId, slaveId);
        if (!mOk || masterId != zhiyubacklight::kChipId) {
            IOLog("ZhiyuBacklight: master AW99706 probe failed (ok=%u id=%#x expected=%#x)\n",
                  unsigned(mOk), unsigned(masterId), unsigned(zhiyubacklight::kChipId));
            io.finishBurst();
            shutdown();
            return false;
        }
        hasSlave = sOk && (slaveId == zhiyubacklight::kChipId);
        if (!zhiyubacklight::readLampState(io, 0u, s[0])) {
            IOLog("ZhiyuBacklight: failed reading master AW99706 state\n");
            io.finishBurst();
            shutdown();
            return false;
        }
        if (hasSlave && zhiyubacklight::readLampState(io, 1u, s[1])) {
            // Ensure slave CFG2 (ILED_MAX) matches master so left/right halves have identical luminance.
            if (s[1].cfg2 != s[0].cfg2) {
                IOLog("ZhiyuBacklight: syncing slave CFG2 %#x -> %#x\n", unsigned(s[1].cfg2), unsigned(s[0].cfg2));
                (void)io.write(1u, zhiyubacklight::kRegCfg2, s[0].cfg2);
                s[1].cfg2 = s[0].cfg2;
            }
        }
        io.finishBurst();
    }

    setProperty("zhiyu-master-id", uint64_t(masterId), 32);
    setProperty("zhiyu-slave-id", uint64_t(slaveId), 32);
    setProperty("zhiyu-dual-aw99706", hasSlave);

    policy.minBrightness = kMinCode;
    policy.target = policy.clampCode(s[0].code ? s[0].code : 1600u);
    policy.displayPower = s[0].on() || s[0].code != 0;
    policy.systemAwake = true;

    if (!publish(policy.displayPower ? policy.target : 0, true)) {
        shutdown();
        return false;
    }
    const bool initialApplied = recordReadback(s, true, policy.target, policy.displayPower, 0u);

    IOLockLock(stateLock);
    policy.appliedSeq = 0u;
    policy.appliedOk = initialApplied;
    workerStop = false;
    workerDone = false;
    workerRunning = true;
    IOLockUnlock(stateLock);

    thread_t worker = nullptr;
    if (kernel_thread_start(workerEntry, this, &worker) != KERN_SUCCESS) {
        IOLog("ZhiyuBacklight: failed to start worker thread\n");
        IOLockLock(stateLock);
        workerRunning = false;
        IOLockUnlock(stateLock);
        shutdown();
        return false;
    }
    thread_deallocate(worker);

    IOLockLock(stateLock);
    policy.ready = true;
    IOLockUnlock(stateLock);

    static IOPMPowerState states[2] = {
        {kIOPMPowerStateVersion1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0},
        {kIOPMPowerStateVersion1, kIOPMPowerOn | kIOPMDeviceUsable, kIOPMPowerOn, kIOPMPowerOn, 0, 0, 0, 0, 0, 0, 0, 0},
    };
    PMinit();
    pmJoined = true;
    if (auto *plat = IOService::getPlatform()) plat->PMRegisterDevice(provider, this);
    if (registerPowerDriver(this, states, 2) == kIOReturnSuccess) changePowerStateTo(1);

    __atomic_store_n(&gBacklight, this, __ATOMIC_RELEASE);
    if (!gBacklightOidRegistered) {
        bzero(&gBacklightOid, sizeof(gBacklightOid));
        gBacklightOid.oid_parent = &sysctl__machdep_children;
        gBacklightOid.oid_number = OID_AUTO;
        gBacklightOid.oid_kind = int(CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_LOCKED | CTLFLAG_OID2);
        gBacklightOid.oid_name = "zhiyu_backlight";
        gBacklightOid.oid_handler = zhiyuBacklightSysctl;
        gBacklightOid.oid_fmt = "I";
        gBacklightOid.oid_descr = "Lenovo TB378FC dual-AW99706 backlight code (41..4095, 0 when display off)";
        gBacklightOid.oid_version = SYSCTL_OID_VERSION;
        sysctl_register_oid(&gBacklightOid);
        gBacklightOidRegistered = true;
    }

    registerService();
    IOLog("ZhiyuBacklight: dual AW99706 ready (master id=%#x code=%u cfg2=%#x cfgD=%#x; slave=%u id=%#x code=%u cfg2=%#x)\n",
          unsigned(masterId), unsigned(s[0].code), unsigned(s[0].cfg2), unsigned(s[0].cfgD),
          unsigned(hasSlave), unsigned(slaveId), unsigned(s[1].code), unsigned(s[1].cfg2));
    return true;
}

void ZhiyuBacklight::shutdown()
{
    if (gBacklightOidRegistered) {
        __atomic_store_n(&gBacklight, nullptr, __ATOMIC_RELEASE);
        sysctl_unregister_oid(&gBacklightOid);
        gBacklightOidRegistered = false;
    }
    if (stateLock) {
        IOLockLock(stateLock);
        policy.ready = false;
        workerStop = true;
        IOLockWakeup(stateLock, &policy, false);
        while (workerRunning && !workerDone) {
            IOLockSleep(stateLock, &workerDone, THREAD_UNINT);
        }
        workerRunning = false;
        IOLockUnlock(stateLock);
    }
    if (pmJoined) {
        pmJoined = false;
        PMstop();
    }
    buses[0].close();
    buses[1].close();
}

void ZhiyuBacklight::stop(IOService *provider)
{
    shutdown();
    IOService::stop(provider);
}

void ZhiyuBacklight::free()
{
    shutdown();
    if (stateLock) { IOLockFree(stateLock); stateLock = nullptr; }
    if (hwLock) { IOLockFree(hwLock); hwLock = nullptr; }
    IOService::free();
}

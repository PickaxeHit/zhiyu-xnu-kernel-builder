/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../BatteryWire.h"

int main(void)
{
    PbmState b;
    uint8_t q[28], r[528] = {0};
    uint32_t pdos[7];
    erhai_battery_init(&b);
    assert(b.layout == PbmLayoutOplus && pagani_bm_property(&b, PbmTemperature) == 12);
    assert(pagani_bm_enable_request(q) == 28 && !pbat_le32(q+24));
    pagani_bm_refresh(&b, 1);
    assert(pagani_bm_next(&b, q) == 24 && pbat_le32(q+16) == 0);
    memcpy(r, q, 24);
    pbat_put32(r+16, 3);
    assert(erhai_battery_receive(&b, r, 23) == PbmIgnored);
    assert(erhai_battery_receive(&b, r, 25) == PbmIgnored);
    pbat_put32(r, PBM_OWNER+1);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored);
    pbat_put32(r, PBM_OWNER); pbat_put32(r+4, PBM_TYPE_NOTIFY);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored);
    pbat_put32(r+4, PBM_TYPE_REQUEST); pbat_put32(r+8, PBM_OP_USB_GET);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored);
    pbat_put32(r+8, PBM_OP_BATTERY_GET); pbat_put32(r+12, 1);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored);
    pbat_put32(r+12, 0);
    assert(erhai_battery_receive(&b, r, 24) == PbmAnswer && b.value[PbmStatus] == 3);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored);
    assert(pagani_bm_next(&b, q) == 24);
    pbat_put32(r+12, pbat_le32(q+16)); pbat_put32(r+20, 1);
    assert(erhai_battery_receive(&b, r, 24) == PbmAnswer && !pagani_bm_has(&b, PbmPresent));
    erhai_battery_init(&b);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored && !b.valid);
    assert(!pagani_bm_set(&b, PBM_OP_USB_SET, PbmPropUsbInputLimit, 100, 42));
    assert(pagani_bm_next(&b, q) == 24);
    pbat_put32(r+8, PBM_OP_USB_SET); pbat_put32(r+12, 4);
    assert(erhai_battery_receive(&b, r, 24) == PbmIgnored && b.set_in_flight);
    pbat_put32(r+12, 5); pbat_put32(r+20, 7);
    assert(erhai_battery_receive(&b, r, 24) == PbmSetDone && b.last_set_result == 7 && !b.sets_ok);
    pbat_put32(r+8, PBM_OP_NOTIFY); pbat_put32(r+4, PBM_TYPE_NOTIFY);
    assert(erhai_battery_receive(&b, r, 12) == PbmIgnored);
    assert(erhai_battery_receive(&b, r, 16) == PbmNotified);
    pbat_put32(r+8, ERHAI_READ_PDOS); pbat_put32(r+4, PBM_TYPE_REQUEST);
    pbat_put32(r+524, 20);
    pbat_put32(r+20, (100 << 10) | 300); pbat_put32(r+24, (180 << 10) | 200);
    pbat_put32(r+28, 3u << 30);
    assert(erhai_source_pdos(r, 527, pdos) == 0);
    assert(erhai_source_pdos(r, 528, pdos) == 3 && pdos[1] == ((180 << 10) | 200));
    pbat_put32(r+524, 15); assert(erhai_source_pdos(r, 528, pdos) == 0);
    pbat_put32(r+524, 516); assert(erhai_source_pdos(r, 528, pdos) == 0);
    pbat_put32(r+524, 12); pbat_put32(r+20, 0);
    assert(erhai_source_pdos(r, 528, pdos) == 0);
    puts("PASS board frame validation, scalar and SET correlation, OPLUS source PDOs");
    return 0;
}

// Host unit tests for drivers/ufs/PersistMac.h.
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <string>
#include <vector>

#include "PersistMac.h"

using zhiyu_persist::PersistMacResult;
using zhiyu_persist::Scratch;
using zhiyu_persist::readPersistMacs;

struct MemImage {
  std::vector<uint8_t> data;
  uint64_t blocks4k() const { return data.size() / 4096U; }
};

static bool memRead4k(void *ctx, uint64_t rel4kLba, uint8_t dst[4096])
{
  const auto *img = static_cast<const MemImage *>(ctx);
  const uint64_t off = rel4kLba * 4096U;
  if (off + 4096U > img->data.size()) return false;
  memcpy(dst, img->data.data() + off, 4096U);
  return true;
}

static MemImage loadFile(const char *path)
{
  FILE *f = fopen(path, "rb");
  assert(f && "failed to open image file");
  assert(fseek(f, 0, SEEK_END) == 0);
  const long sz = ftell(f);
  assert(sz > 0);
  assert(fseek(f, 0, SEEK_SET) == 0);
  MemImage img;
  img.data.resize(static_cast<size_t>(sz));
  assert(fread(img.data.data(), 1, static_cast<size_t>(sz), f) == static_cast<size_t>(sz));
  fclose(f);
  return img;
}

static void runCmd(const std::string &cmd)
{
  const int rc = system(cmd.c_str());
  if (rc != 0) {
    fprintf(stderr, "command failed (%d): %s\n", rc, cmd.c_str());
    abort();
  }
}

static void writeBytes(const std::string &path, const void *buf, size_t len)
{
  FILE *f = fopen(path.c_str(), "wb");
  assert(f);
  assert(fwrite(buf, 1, len, f) == len);
  fclose(f);
}

static bool macEq(const uint8_t a[6], uint8_t b0, uint8_t b1, uint8_t b2, uint8_t b3, uint8_t b4, uint8_t b5)
{
  const uint8_t b[6] = {b0, b1, b2, b3, b4, b5};
  return memcmp(a, b, 6) == 0;
}

static void testStockPersist()
{
  MemImage img = loadFile("/nosnap/gt13-port/TB378_ZUXOS_2.0.10.252_Tool/image/persist.img");
  Scratch scratch = {};
  PersistMacResult res = {};
  const bool ok = readPersistMacs(img.blocks4k(), memRead4k, &img, &scratch, &res);
  assert(!ok);
  assert(!res.hasWifi);
  assert(!res.hasBt);
  assert(strcmp(res.status, "no-mac-files") == 0);
  printf("PASS test 1: stock persist.img parsed cleanly (%s)\n", res.status);
}

static void test4kBothFiles()
{
  const std::string dir = "/nosnap/zhiyu-xnu-projects/out/tmp/pmac_t2";
  runCmd("rm -rf " + dir + " && mkdir -p " + dir);
  const std::string imgPath = dir + "/persist.img";
  const std::string bdPath = dir + "/bd_addr.bin";
  const std::string wlanPath = dir + "/wlan_mac.bin";

  uint8_t bdBuf[32] = {};
  memcpy(bdBuf, "68:92:68:53:4d:ce", 17);
  writeBytes(bdPath, bdBuf, sizeof(bdBuf));

  const char wlanTxt[] = "# factory\r\nIntf0MacAddress=689268534DCF\r\nIntf1MacAddress=689268534DD0\r\nEND\r\n";
  writeBytes(wlanPath, wlanTxt, sizeof(wlanTxt) - 1);

  runCmd("truncate -s 32M " + imgPath);
  runCmd("mkfs.ext4 -q -b 4096 -I 128 -O has_journal,ext_attr,dir_index,filetype,extent,sparse_super,large_file,huge_file,uninit_bg,dir_nlink,extra_isize " + imgPath);
  runCmd("debugfs -w -R 'mkdir peach_v2' " + imgPath + " >/dev/null 2>&1");
  runCmd("debugfs -w -R 'write " + bdPath + " bd_addr.bin' " + imgPath + " >/dev/null 2>&1");
  runCmd("debugfs -w -R 'write " + wlanPath + " peach_v2/wlan_mac.bin' " + imgPath + " >/dev/null 2>&1");

  MemImage img = loadFile(imgPath.c_str());
  Scratch scratch = {};
  PersistMacResult res = {};
  assert(readPersistMacs(img.blocks4k(), memRead4k, &img, &scratch, &res));
  assert(res.hasBt && res.hasWifi && res.wifiFromFile);
  assert(macEq(res.btMac, 0x68, 0x92, 0x68, 0x53, 0x4d, 0xce));
  assert(macEq(res.wifiMac, 0x68, 0x92, 0x68, 0x53, 0x4d, 0xcf));
  runCmd("rm -rf " + dir);
  printf("PASS test 2: 4KiB ext4 (stock features) both MAC files (%s)\n", res.status);
}

static void test4kCarryFromBt()
{
  const std::string dir = "/nosnap/zhiyu-xnu-projects/out/tmp/pmac_t3";
  runCmd("rm -rf " + dir + " && mkdir -p " + dir);
  const std::string imgPath = dir + "/persist.img";
  const std::string bdPath = dir + "/bd_addr.bin";

  const char bdTxt[] = "68:92:68:53:4d:ff\n";
  writeBytes(bdPath, bdTxt, sizeof(bdTxt) - 1);

  runCmd("truncate -s 16M " + imgPath);
  runCmd("mkfs.ext4 -q -b 4096 -I 128 -O dir_index,extent,extra_isize " + imgPath);
  runCmd("debugfs -w -R 'write " + bdPath + " bd_addr.bin' " + imgPath + " >/dev/null 2>&1");

  MemImage img = loadFile(imgPath.c_str());
  Scratch scratch = {};
  PersistMacResult res = {};
  assert(readPersistMacs(img.blocks4k(), memRead4k, &img, &scratch, &res));
  assert(res.hasBt && res.hasWifi && !res.wifiFromFile);
  assert(macEq(res.btMac, 0x68, 0x92, 0x68, 0x53, 0x4d, 0xff));
  assert(macEq(res.wifiMac, 0x68, 0x92, 0x68, 0x53, 0x4e, 0x00));
  runCmd("rm -rf " + dir);
  printf("PASS test 3: BT-only carry derivation to Wi-Fi (%s)\n", res.status);
}

static void test1kLegacyNonExtent()
{
  const std::string dir = "/nosnap/zhiyu-xnu-projects/out/tmp/pmac_t4";
  runCmd("rm -rf " + dir + " && mkdir -p " + dir);
  const std::string imgPath = dir + "/persist.img";
  const std::string bdPath = dir + "/bd_addr.bin";
  const std::string wlanPath = dir + "/wlan_mac.bin";

  const char bdTxt[] = "689268534daa";
  writeBytes(bdPath, bdTxt, sizeof(bdTxt) - 1);
  const char wlanTxt[] = "Intf0MacAddress=68:92:68:53:4d:ab\n";
  writeBytes(wlanPath, wlanTxt, sizeof(wlanTxt) - 1);

  runCmd("truncate -s 8M " + imgPath);
  runCmd("mkfs.ext4 -q -b 1024 -I 128 -O ^extent,^64bit,^metadata_csum " + imgPath);
  runCmd("debugfs -w -R 'write " + bdPath + " bd_addr.bin' " + imgPath + " >/dev/null 2>&1");
  runCmd("debugfs -w -R 'write " + wlanPath + " wlan_mac.bin' " + imgPath + " >/dev/null 2>&1");

  MemImage img = loadFile(imgPath.c_str());
  Scratch scratch = {};
  PersistMacResult res = {};
  assert(readPersistMacs(img.blocks4k(), memRead4k, &img, &scratch, &res));
  assert(res.hasBt && res.hasWifi && res.wifiFromFile);
  assert(macEq(res.btMac, 0x68, 0x92, 0x68, 0x53, 0x4d, 0xaa));
  assert(macEq(res.wifiMac, 0x68, 0x92, 0x68, 0x53, 0x4d, 0xab));
  runCmd("rm -rf " + dir);
  printf("PASS test 4: 1KiB non-extent ext4 + root /wlan_mac.bin (%s)\n", res.status);
}

static void test64BitInode256()
{
  const std::string dir = "/nosnap/zhiyu-xnu-projects/out/tmp/pmac_t5";
  runCmd("rm -rf " + dir + " && mkdir -p " + dir);
  const std::string imgPath = dir + "/persist.img";
  const std::string bdPath = dir + "/bd_addr.bin";
  const std::string wlanPath = dir + "/wlan_mac.bin";

  const char bdTxt[] = "A4:50:46:11:22:33\0\0\0";
  writeBytes(bdPath, bdTxt, sizeof(bdTxt) - 1);
  const char wlanTxt[] = "Intf0MacAddress=A45046112234\n";
  writeBytes(wlanPath, wlanTxt, sizeof(wlanTxt) - 1);

  runCmd("truncate -s 32M " + imgPath);
  runCmd("mkfs.ext4 -q -b 4096 -I 256 -O 64bit,extent,dir_index " + imgPath);
  runCmd("debugfs -w -R 'mkdir peach_v2' " + imgPath + " >/dev/null 2>&1");
  runCmd("debugfs -w -R 'write " + bdPath + " bd_addr.bin' " + imgPath + " >/dev/null 2>&1");
  runCmd("debugfs -w -R 'write " + wlanPath + " peach_v2/wlan_mac.bin' " + imgPath + " >/dev/null 2>&1");

  MemImage img = loadFile(imgPath.c_str());
  Scratch scratch = {};
  PersistMacResult res = {};
  assert(readPersistMacs(img.blocks4k(), memRead4k, &img, &scratch, &res));
  assert(res.hasBt && res.hasWifi && res.wifiFromFile);
  assert(macEq(res.btMac, 0xa4, 0x50, 0x46, 0x11, 0x22, 0x33));
  assert(macEq(res.wifiMac, 0xa4, 0x50, 0x46, 0x11, 0x22, 0x34));
  runCmd("rm -rf " + dir);
  printf("PASS test 5: 64bit + 256B inode ext4 (%s)\n", res.status);
}

static void testAdversarial()
{
  // 1. Corrupt magic.
  MemImage bad;
  bad.data.assign(16384, 0);
  Scratch scratch = {};
  PersistMacResult res = {};
  assert(!readPersistMacs(bad.blocks4k(), memRead4k, &bad, &scratch, &res));
  assert(strcmp(res.status, "bad-ext4-magic") == 0);

  // 2. Truncated partition (0 blocks).
  assert(!readPersistMacs(0, memRead4k, &bad, &scratch, &res));

  // 3. Invalid MAC parsers (multicast, all-zero, all-ff).
  uint8_t mac[6] = {};
  assert(!zhiyu_persist::parseBdAddrBin(reinterpret_cast<const uint8_t *>("01:02:03:04:05:06"), 17, mac));
  assert(!zhiyu_persist::parseBdAddrBin(reinterpret_cast<const uint8_t *>("00:00:00:00:00:00"), 17, mac));
  assert(!zhiyu_persist::parseBdAddrBin(reinterpret_cast<const uint8_t *>("ff:ff:ff:ff:ff:ff"), 17, mac));
  assert(!zhiyu_persist::parseWlanMacBin(reinterpret_cast<const uint8_t *>("Intf0MacAddress=010203040506\n"), 29, mac));
  assert(!zhiyu_persist::parseWlanMacBin(reinterpret_cast<const uint8_t *>("Intf0MacAddress=000000000000\n"), 29, mac));

  // 4. Zero rec_len in root directory block & out-of-bounds extent in real image clone.
  MemImage img = loadFile("/nosnap/gt13-port/TB378_ZUXOS_2.0.10.252_Tool/image/persist.img");
  // Find root inode (inode 2) block offset from stock image: parse sb to locate it cleanly.
  zhiyu_persist::detail::FsInfo fs = {};
  fs.partBlocks4k = img.blocks4k();
  fs.read4k = memRead4k;
  fs.ctx = &img;
  fs.scratch = &scratch;
  const char *st = nullptr;
  assert(zhiyu_persist::detail::parseSuperblock(fs, &st));
  zhiyu_persist::detail::Inode rootIno = {};
  assert(zhiyu_persist::detail::readInode(fs, 2U, &rootIno));
  uint64_t rootDirBlk = 0;
  assert(zhiyu_persist::detail::resolveBlock(fs, rootIno, 0U, &rootDirBlk) && rootDirBlk > 0);
  // Zero rec_len of first entry in root directory block -> must terminate safely.
  {
    MemImage corrupt = img;
    corrupt.data[rootDirBlk * 4096U + 4U] = 0;
    corrupt.data[rootDirBlk * 4096U + 5U] = 0;
    assert(!readPersistMacs(corrupt.blocks4k(), memRead4k, &corrupt, &scratch, &res));
    assert(!res.hasBt && !res.hasWifi);
  }
  // Out-of-bounds extent ee_start_lo on root inode -> must fail safely.
  {
    MemImage corrupt = img;
    const uint64_t gdOff = static_cast<uint64_t>(fs.bgdtFirstBlock) * fs.blockSize;
    const uint32_t itableLo = zhiyu_persist::detail::le32(corrupt.data.data() + gdOff + 0x08U);
    const uint64_t ino2Off = static_cast<uint64_t>(itableLo) * fs.blockSize + fs.inodeSize;
    // i_block + 12 (leaf 0) + 8 (ee_start_lo)
    const uint64_t startLoOff = ino2Off + 0x28U + 12U + 8U;
    corrupt.data[startLoOff + 0] = 0xFF;
    corrupt.data[startLoOff + 1] = 0xFF;
    corrupt.data[startLoOff + 2] = 0xFF;
    corrupt.data[startLoOff + 3] = 0x7F;
    assert(!readPersistMacs(corrupt.blocks4k(), memRead4k, &corrupt, &scratch, &res));
    assert(!res.hasBt && !res.hasWifi);
  }
  printf("PASS test 6: adversarial/corrupt inputs rejected safely\n");
}

int main()
{
  testStockPersist();
  test4kBothFiles();
  test4kCarryFromBt();
  test1kLegacyNonExtent();
  test64BitInode256();
  testAdversarial();
  printf("ALL 6 PERSIST MAC TESTS PASSED\n");
  return 0;
}

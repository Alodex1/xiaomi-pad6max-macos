// SPDX-License-Identifier: BSD-2-Clause-Patent
// The pure parts of FairPlayIdentity.cpp (FairPlay-only device identity): which by-name device-tree lookup gets an answer
// and the values, from SHA-256(label || /chosen unique-chip-id). Host-tested by scripts/check-fairplay-identity-host.py.
#ifndef SHENG_FAIRPLAY_IDENTITY_H
#define SHENG_FAIRPLAY_IDENTITY_H
#include <stddef.h>
#include <stdint.h>
#include <string.h>

enum {
    SHENG_FP_SERIAL_BYTES = 32,     // a Mac's serial-number: the characters, zero padded to 32 bytes
    SHENG_FP_SERIAL_CHARS = 10,
    SHENG_FP_MLB_BYTES = 32,        // a Mac's mlb-serial-number: 17-char MLB, zero padded to 32 bytes
    SHENG_FP_MLB_CHARS = 17,
    SHENG_FP_DEVICE_ID_BYTES = 16,  // a Mac's /chosen unique-device-id
    SHENG_FP_PRODUCT_ID_BYTES = 20, // /product product-id: FairPlayIOKit::GetProductID requires exactly 20 bytes
};

enum sheng_fp_answer {
    SHENG_FP_NONE = 0,
    SHENG_FP_SERIAL = 1,
    SHENG_FP_DEVICE_ID = 2,
    SHENG_FP_PRODUCT_ID = 3,
    SHENG_FP_MLB = 4,
};

static const char sheng_fp_bundle[] = "com.apple.driver.FairPlayIOKit";
static const char sheng_fp_serial_label[] = "UniXNU FairPlay serial-number";
static const char sheng_fp_mlb_label[] = "UniXNU FairPlay mlb-serial-number";
static const char sheng_fp_device_id_label[] = "UniXNU FairPlay unique-device-id";
// K114cAP's product id (DeviceTree.k114cap), the product the macOS profile names (Mac17,11). It is a model constant, not a
// device identity. Only FairPlay gets it: with it in the device tree, MobileGestalt knows the XDR display and Photos turns on
// full HDR, which this Metal cannot show (CAMetalLayerInvalid, cd42).
static const uint8_t sheng_fp_product_id[SHENG_FP_PRODUCT_ID_BYTES] = {
    0xd7, 0xd8, 0xc5, 0x29, 0xda, 0x92, 0xe0, 0x37, 0xb5, 0xc4, 0xef, 0x4d, 0x7b, 0x51, 0x76, 0x5b, 0x65, 0x7f, 0x1d, 0xe5};
// 0-9 and A-Z without I and O.
static const char sheng_fp_serial_alphabet[] = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ";

static inline int sheng_fp_key_wanted(const char *key)
{
    return key && (!strcmp(key, "serial-number") || !strcmp(key, "mlb-serial-number") ||
                   !strcmp(key, "unique-device-id") || !strcmp(key, "product-id"));
}

// When platform-serial=1 (default on macOS), allow core-kernel IOPlatformExpertDevice::configureDefaults() and other root
// lookups to read the deterministic 10-char randomized serial-number (and 17-char mlb-serial-number) so XNU publishes
// IOPlatformSerialNumber and IODeviceTree:/ mlb-serial-number for apsd/IDS NAC validation.
// unique-device-id and K114cAP's product-id remain strictly FairPlayIOKit-only so MobileGestalt never turns on Photos HDR.
static inline int sheng_fp_public_serial(const char *key, int entry_is_root, int platform_serial_enabled)
{
    return platform_serial_enabled != 0 && entry_is_root != 0 && key && !strcmp(key, "serial-number");
}

static inline int sheng_fp_public_mlb(const char *key, int entry_is_root, int platform_serial_enabled)
{
    return platform_serial_enabled != 0 && entry_is_root != 0 && key && !strcmp(key, "mlb-serial-number");
}

// The answer for a lookup of KEY on an entry (the device-tree root or not) by a caller in the kext BUNDLE (a name buffer of
// CAPACITY bytes, as OSKextLoadedKextSummary.name; NULL when the caller is in no loaded kext).
static inline enum sheng_fp_answer sheng_fp_answer_for(const char *key, int entry_is_root, const char *bundle,
                                                        size_t capacity)
{
    if (!key || !bundle) {
        return SHENG_FP_NONE;
    }
    const size_t want = sizeof(sheng_fp_bundle) - 1;
    size_t length = 0;
    while (length < capacity && bundle[length]) {
        ++length;
    }
    if (length != want || length == capacity || memcmp(bundle, sheng_fp_bundle, want) != 0) {
        return SHENG_FP_NONE;
    }
    if (!strcmp(key, "serial-number")) {
        return entry_is_root ? SHENG_FP_SERIAL : SHENG_FP_NONE;
    }
    if (!strcmp(key, "mlb-serial-number")) {
        return entry_is_root ? SHENG_FP_MLB : SHENG_FP_NONE;
    }
    if (!strcmp(key, "unique-device-id")) {
        return SHENG_FP_DEVICE_ID;
    }
    if (!strcmp(key, "product-id")) {
        return SHENG_FP_PRODUCT_ID;
    }
    return SHENG_FP_NONE;
}

static inline void sheng_fp_serial_from_digest(const uint8_t digest[32], uint8_t out[SHENG_FP_SERIAL_BYTES])
{
    memset(out, 0, SHENG_FP_SERIAL_BYTES);
    for (unsigned i = 0; i < SHENG_FP_SERIAL_CHARS; ++i) {
        out[i] = (uint8_t)sheng_fp_serial_alphabet[digest[i] % (sizeof(sheng_fp_serial_alphabet) - 1)];
    }
}

static inline void sheng_fp_mlb_from_digest(const uint8_t digest[32], uint8_t out[SHENG_FP_MLB_BYTES])
{
    memset(out, 0, SHENG_FP_MLB_BYTES);
    for (unsigned i = 0; i < SHENG_FP_MLB_CHARS; ++i) {
        out[i] = (uint8_t)sheng_fp_serial_alphabet[digest[i] % (sizeof(sheng_fp_serial_alphabet) - 1)];
    }
}

static inline void sheng_fp_device_id_from_digest(const uint8_t digest[32], uint8_t out[SHENG_FP_DEVICE_ID_BYTES])
{
    memcpy(out, digest, SHENG_FP_DEVICE_ID_BYTES);
}

// Deterministic locally-administered unicast Wi-Fi MAC derived from /chosen unique-chip-id (FNV-1a).
// Shared by FairPlayIdentity.cpp (early /chosen/mac-address-wifi0 publication for AAAbsintheSigner /
// Apple ID) and YudiWifiPlatform.cpp (fallback when WCN6855 firmware reports QCA placeholder 00:03:7f:*).
static inline void sheng_fp_wifi_mac_from_chip_id(uint64_t chip, uint8_t out[6])
{
    uint64_t h = 0xcbf29ce484222325ULL;
    for (unsigned i = 0; i < 8u; ++i) {
        h ^= (chip >> (i * 8u)) & 0xffULL;
        h *= 0x100000001b3ULL;
    }
    for (unsigned i = 0; i < 6u; ++i) {
        out[i] = (uint8_t)((h >> (i * 8u)) & 0xffu);
    }
    out[0] = (uint8_t)((out[0] & 0xfeu) | 0x02u);
}

#endif

// SPDX-License-Identifier: BSD-2-Clause-Patent
// What compiled shaders and the code that runs them agree on. The compiler plug-in and the driver build this one file, and its
// digest is part of Metal's cache identity, so a change here empties every shader cache.
#pragma once
#include <bit>
#include <stdint.h>
#include <type_traits>
#include <vulkan/vulkan_core.h>

namespace shader {

// The GPU that shaders are compiled for. The backend opens no other.
constexpr uint32_t chipID = 0x44050001;                // SM8750's Adreno 830
constexpr uint64_t ucheTrapBase = 0x1fffffffff000;

// What Metal's compiler service hands the plug-in: serialized bitcode (bit 8) of this version, in which it has already written the
// fetch of tessellation control points (3 and 4) and of a compute function's stage-in (unless 6) as buffer reads. The hardware fetches
// vertex attributes, so bit 2 is off; so is bit 5, for vertex outputs that the fragment function does not read to be left out.
constexpr int bitcodeVersion = 32023;
constexpr uint64_t serviceFlags = 1 << 3 | 1 << 4 | 1 << 8;
// OpenGL's translator calls every integer output of a vertex function unsigned, which the service then finds unlike the fragment function's
// input. With bit 5 it does not compare or number them, so the driver connects the stages, as Apple's do.
constexpr uint64_t openGLServiceFlags = serviceFlags | 1 << 5;

enum class Stage : uint8_t { Vertex, Fragment, Compute };

struct Tessellation {
    uint8_t vertices;              // of the domain: 3 triangle, 4 quad, 0 no tessellation
    uint8_t partition;             // MTLTessellationPartitionMode
    uint8_t clockwise;
    uint8_t controlPoints;
    bool operator==(const Tessellation &) const = default;
};

// How a colour attachment holds what the fragment function writes. Coded is BGR10_XR: r * 510 / 1023 + 384 / 1023, and its inverse where
// the function reads the attachment. The hardware blends the codes, so blending decides what becomes of the added constant.
enum class ColorCode : uint8_t { Plain, Coded, CodedTimesAlpha, CodedWithoutConstant };

// Everything outside the function itself that its machine code depends on.
struct CompileKey {
    Stage stage;
    uint8_t samples;               // fragment: the raster sample count
    uint8_t amplification;         // vertex, fragment: the most views one vertex may go to
    uint8_t flipsPointCoord;       // fragment: a point's coordinate goes up, not down
    Tessellation tessellation;     // vertex
    uint16_t threads[3];           // compute: the threadgroup size the pipeline requires, or zero
    uint16_t colorCodes;           // fragment: a ColorCode of two bits per colour attachment
    uint64_t codedTextures;        // fragment, compute: the textures of index 0 to 63 that TextureCodes describes
    uint32_t varyings[32];         // vertex: CompiledStage::varyings of the fragment function

    constexpr ColorCode colorCode(unsigned attachment) const { return ColorCode(colorCodes >> 2 * attachment & 3); }
    bool operator==(const CompileKey &) const = default;
};
static_assert(std::has_unique_object_representations_v<CompileKey>);

// A texture that holds codes, not colours: a video frame or an extended range. The function samples or reads it as it lies, four codes, and
// a second plane at the same normalized coordinates through a linear filter: its red is the fourth code when it holds alpha, else its red
// and green are the second and third. Then red, green and blue are matrix * (first three codes, 1), through sRGB's curve if that is asked
// for, which goes on below zero as its mirror image; and alpha is the fourth code * alpha[0] + alpha[1].
struct TextureCodes {
    float matrix[3][4];
    float alpha[2];
    uint32_t plane;                // the heap slot of the second plane, or zero
    uint32_t planeIsAlpha;
    uint32_t srgb;
};

// The half precision factors MTL{Triangle,Quad}TessellationFactorsHalf of patch p of instance i, to be multiplied by scale, are at
// address + i * instanceStride + p * patchStride. A patch is drawn as one vertex whose index is p.
struct TessellationFactors {
    uint64_t address;
    uint32_t instanceStride, patchStride;
    float scale;
    float most;                    // where Metal clamps the scaled factors: maxTessellationFactor
    uint64_t controlPointIndices;  // of drawIndexedPatches: an address
};

// What a compute function asks about its dispatch.
struct Grid {
    uint32_t threads[3];           // zero for a grid of whole threadgroups
    uint32_t origin[3], size[3];   // the stage-in region; a size of zero bounds nothing
};

// The arguments of a stage, as the shader finds them: a record whose address is the stage's push constant. Bit n of a mask is the
// Metal index n. The record holds, for used indices only and in this order, a GPU address per buffer (uint64_t), then a heap slot
// per texture and per sampler and a byte offset per threadgroup buffer (uint32_t each), then the coded textures, the grid and the
// tessellation factors.
struct Arguments {
    uint32_t buffers, writtenBuffers;
    uint64_t textures[2], writtenTextures[2];
    uint32_t samplers;             // bits 0-15 the API's, bits 16-31 the function's own constant samplers
    uint32_t threadgroupBuffers;
    uint32_t readsGrid;            // compute: the record has a Grid
    uint32_t tessellated;          // vertex: the record has TessellationFactors
    uint64_t codedTextures;        // a TextureCodes each

    constexpr uint32_t bufferOffset(unsigned n) const { return 8 * below(buffers, n); }
    constexpr uint32_t textureOffset(unsigned n) const {
        return 8 * std::popcount(buffers) + 4 * (n < 64 ? below(textures[0], n) : std::popcount(textures[0]) + below(textures[1], n - 64));
    }
    constexpr uint32_t samplerOffset(unsigned n) const { return textureOffset(128) + 4 * below(samplers, n); }
    constexpr uint32_t threadgroupOffset(unsigned n) const { return samplerOffset(32) + 4 * below(threadgroupBuffers, n); }
    constexpr uint32_t codesOffset(unsigned n) const { return threadgroupOffset(32) + sizeof(TextureCodes) * below(codedTextures, n); }
    constexpr uint32_t gridOffset() const { return codesOffset(64); }
    constexpr uint32_t factorsOffset() const { return (codesOffset(64) + 7) & ~7u; }
    constexpr uint32_t bytes() const { return tessellated ? factorsOffset() + sizeof(TessellationFactors) : gridOffset() + (readsGrid ? sizeof(Grid) : 0); }

private:
    static constexpr int below(uint64_t mask, unsigned n) { return std::popcount(n < 64 ? mask & ((uint64_t(1) << n) - 1) : mask); }
};

constexpr unsigned mostThreads = 1024;                 // of a threadgroup

// Push constants: one record address per stage, so a graphics pipeline's stages never share one.
constexpr uint32_t pushConstantBytes = 16;
constexpr uint32_t recordAddressOffset(Stage stage) { return stage == Stage::Fragment ? 8 : 0; }

// One heap of 64-byte descriptors holds every texture and sampler of the process; MTLResourceID is the slot. A texture is a slot to
// sample or read, followed by one to write each of the levels it was made to be written at. Those show a cube as an array of its faces.
constexpr uint32_t heapSlotBytes = 64;
constexpr uint32_t writableSlot(uint32_t texture, uint32_t level = 0) { return texture + 1 + level; }

constexpr uint8_t filterCubic = 2;                     // VK_FILTER_CUBIC_EXT does not fit

// A sampler from either source, MTLSamplerDescriptor or a constexpr in the shader.
struct SamplerState {
    uint8_t minFilter, magFilter;                      // VkFilter, or filterCubic
    uint8_t mipmapMode;                                // VkSamplerMipmapMode
    uint8_t addressU, addressV, addressW;              // VkSamplerAddressMode
    uint8_t borderColor;                               // VkBorderColor
    uint8_t compareOp;                                 // VkCompareOp; VK_COMPARE_OP_NEVER compares nothing
    uint8_t maxAnisotropy;
    uint8_t unnormalized;
    uint8_t reduction;                                 // VkSamplerReductionMode
    uint8_t mipmapped;                                 // zero: only the first level
    float lodMin, lodMax, lodBias;
    bool operator==(const SamplerState &) const = default;
};

// What the compiler returns for a function: this, then the code of each hardware stage in turn.
struct CompiledStage {
    CompileKey key;                                    // the one it was compiled for
    Arguments arguments;
    uint32_t constantSamplers;
    SamplerState constantSampler[16];
    uint32_t threadgroupBytes;                         // compute: threadgroup memory the function itself declares
    uint16_t threads[3];                               // compute: the size the function or the key requires, or zero
    uint16_t threadExecutionWidth, maxTotalThreads;
    uint8_t readsAttachments;                          // fragment: colour attachments it reads
    uint8_t writesAttachments;
    uint32_t vertexAttributes, floatAttributes;        // vertex: attribute indices it fetches, and those of floating point
    uint32_t varyings[32];                             // fragment, of OpenGL: hashes of its inputs' names, by location
    uint32_t codeBytes[3];                             // vertex, then tessellation control and evaluation; or the one stage
};

}  // namespace shader

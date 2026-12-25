// SPDX-License-Identifier: BSD-2-Clause-Patent
// What a client has bound for one stage, and how it becomes the record the stage's function reads. A set costs a store and a flag; a
// draw or dispatch after one writes a new record with exactly what the function uses.
#pragma once
#import "Buffer.h"
#import "Hazards.h"
#import "Pipeline.h"
#import "States.h"
#import "Texture.h"
#import "Upkeep.h"

NS_ASSUME_NONNULL_BEGIN

struct BoundBuffer {
    uint64_t address;
    VkBuffer handle;
    VkDeviceSize offset;
    AdrenoMemory *__unsafe_unretained _Nullable memory;                 // null for bytes given by value
    uint32_t stride;                                   // of its elements, when the pipeline leaves that to the encoder
};

class StageArguments {
public:
    // The callers have put the objects in the command buffer's upkeep, so the table holds plain pointers.
    void setBuffer(AdrenoBuffer *_Nullable buffer, NSUInteger offset, NSUInteger index, NSUInteger stride = 0) {
        _buffers[index] = buffer ? BoundBuffer{buffer->_address + offset, buffer->_buffer, offset, buffer->_memory, uint32_t(stride)} : BoundBuffer{};
        _changed = true;
    }
    void setBufferOffset(NSUInteger offset, NSUInteger index) {
        BoundBuffer &bound = _buffers[index];
        bound.address += offset - bound.offset;
        bound.offset = offset;
        _changed = true;
    }
    void setBytes(const Slice &slice, NSUInteger index, NSUInteger stride = 0) {
        _buffers[index] = {slice.address, slice.buffer, slice.offset, nil, uint32_t(stride)};
        _changed = true;
    }
    void setStride(NSUInteger stride, NSUInteger index) { _buffers[index].stride = uint32_t(stride); }
    void setTexture(AdrenoTexture *_Nullable texture, NSUInteger index) {
        _textures[index] = texture;
        if (index < 64) {
            const uint64_t bit = uint64_t(1) << index;
            _coded = texture && texture->_codes ? _coded | bit : _coded & ~bit;
        }
        _changed = true;
    }
    void setSampler(uint32_t slot, NSUInteger index) {
        _samplers[index] = slot;
        _changed = true;
    }
    void setThreadgroupMemory(uint32_t bytes, NSUInteger index) {
        _threadgroupBytes[index] = bytes;
        _changed = true;
    }

    const BoundBuffer &buffer(unsigned index) const { return _buffers[index]; }
    AdrenoTexture *_Nullable texture(unsigned index) const { return _textures[index]; }
    // The textures the function uses that hold codes.
    uint64_t coded(const shader::Arguments &arguments) const { return _coded & arguments.textures[0]; }

    bool changed() const { return _changed; }
    void rewrite() { _changed = true; }

    // Writes a record and returns its address.
    uint64_t write(Upkeep &upkeep, const StageInterface &stage, const shader::Grid *_Nullable grid, uint32_t threadgroupStart,
                   const shader::TessellationFactors *_Nullable factors = nullptr) {
        const shader::Arguments &arguments = stage.arguments;
        const uint32_t bytes = arguments.bytes();
        _changed = false;
        if (!bytes) return 0;
        const Slice record = upkeep.allocate(bytes);
        auto *address = static_cast<uint64_t *>(record.contents);
        forEachBit(arguments.buffers, [&](unsigned i) { *address++ = _buffers[i].address; });
        auto *word = reinterpret_cast<uint32_t *>(address);
        for (int half = 0; half < 2; half++)
            forEachBit(arguments.textures[half], [&](unsigned i) {
                const AdrenoTexture *texture = _textures[64 * half + i];
                *word++ = texture ? texture->_slot : 0;
            });
        for (int half = 0; half < 2; half++)
            forEachBit(arguments.writtenTextures[half], [&](unsigned i) {
                const AdrenoTexture *texture = _textures[64 * half + i];
                if (texture && !texture->_shadersWrite)
                    logRefusal([NSString stringWithFormat:@"a shader's writes to a texture of pixel format %lu, usage %#lx",
                                                          texture->_shape.pixelFormat, texture->_shape.usage]);
            });
        forEachBit(arguments.samplers, [&](unsigned i) { *word++ = i < 16 ? _samplers[i] : stage.constantSamplers[i - 16]; });
        forEachBit(arguments.threadgroupBuffers, [&](unsigned i) {
            *word++ = threadgroupStart;
            threadgroupStart += (_threadgroupBytes[i] + 15) & ~15u;
        });
        forEachBit(arguments.codedTextures, [&](unsigned i) {
            memcpy(word, _textures[i]->_codes.get(), sizeof(shader::TextureCodes));
            word += sizeof(shader::TextureCodes) / sizeof *word;
        });
        if (arguments.readsGrid) memcpy(word, grid, sizeof *grid);
        if (factors) memcpy(static_cast<char *>(record.contents) + arguments.factorsOffset(), factors, sizeof *factors);
        return record.address;
    }

    // Threadgroup memory bound for the function, on top of what it declares.
    uint32_t threadgroupBytes(const shader::Arguments &arguments) const {
        uint32_t bytes = 0;
        forEachBit(arguments.threadgroupBuffers, [&](unsigned i) { bytes += (_threadgroupBytes[i] + 15) & ~15u; });
        return bytes;
    }

    // Calls VISIT(memory, written) for what the function can reach through its arguments.
    template <typename Visit> void forEachMemory(const shader::Arguments &arguments, Visit visit) const {
        forEachBit(arguments.buffers, [&](unsigned i) {
            if (_buffers[i].memory) visit(_buffers[i].memory, arguments.writtenBuffers >> i & 1);
        });
        forEachTexture(arguments, [&](AdrenoTexture *__unsafe_unretained texture, bool written) {
            visit(texture->_memory, written);
            if (texture->_second) visit(texture->_second->_memory, false);
        });
    }
    // Calls VISIT(texture, written) for the function's textures that are copies, see AdrenoTexture.
    template <typename Visit> void forEachCopy(const shader::Arguments &arguments, Visit visit) const {
        forEachTexture(arguments, [&](AdrenoTexture *__unsafe_unretained texture, bool written) {
            if (texture->_copied) visit(texture, written);
        });
    }

private:
    template <typename Visit> void forEachTexture(const shader::Arguments &arguments, Visit visit) const {
        for (int half = 0; half < 2; half++)
            forEachBit(arguments.textures[half], [&](unsigned i) {
                AdrenoTexture *__unsafe_unretained texture = _textures[64 * half + i];
                if (texture) visit(texture, arguments.writtenTextures[half] >> i & 1);
            });
    }

    BoundBuffer _buffers[31] = {};
    AdrenoTexture *__unsafe_unretained _Nullable _textures[128] = {};
    uint32_t _samplers[16] = {};
    uint32_t _threadgroupBytes[31] = {};
    uint64_t _coded = 0;
    bool _changed = true;
};

NS_ASSUME_NONNULL_END

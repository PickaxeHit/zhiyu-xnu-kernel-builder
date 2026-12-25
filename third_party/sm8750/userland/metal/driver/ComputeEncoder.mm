// SPDX-License-Identifier: BSD-2-Clause-Patent
#import "ComputeEncoder.h"
#import "Arguments.h"
#import "Events.h"
#import "Heap.h"
#import "IndirectCommands.h"
#import "RenderEncoder.h"

#include <algorithm>

@implementation AdrenoComputeEncoder {
    AdrenoCommandBuffer *__unsafe_unretained _owner;
    AdrenoDevice *__unsafe_unretained _device;
    VkCommandBuffer _commands;
    MTLDispatchType _type;

    AdrenoComputePipeline *__unsafe_unretained _pipeline;
    AdrenoComputePipeline *__unsafe_unretained _coded; // the pipeline for the coded textures of the last dispatch
    AdrenoComputePipeline *__unsafe_unretained _bound; // and for the size of its threadgroups
    StageArguments _arguments;
    shader::Grid _grid;                                // that the last record holds

    Accesses _indirect;                                // what the client says its dispatches use
    Copies _copies;                                    // up to date
}

- (instancetype)initWithCommandBuffer:(AdrenoCommandBuffer *)commandBuffer dispatchType:(MTLDispatchType)type {
    if (!(self = [super initWithCommandBuffer:commandBuffer])) return nil;
    _owner = commandBuffer;
    _device = commandBuffer->_device;
    _commands = commandBuffer.commands;
    _type = type;
    _owner->_hazards.beginEncoder();
    return self;
}

- (void)endEncoding {
    _copies.writeBack(_commands, _owner->_hazards);
    [super endEncoding];
}

- (void)refuse:(SEL)method { [_owner fail:NSStringFromSelector(method)]; }
- (NSUInteger)getType { return 1; }                    // compute, as the base class numbers its encoders
- (MTLDispatchType)dispatchType { return _type; }

// ---- arguments

- (void)setComputePipelineState:(id<MTLComputePipelineState>)pipeline {
    AdrenoComputePipeline *next = (AdrenoComputePipeline *)pipeline;
    if (next == _pipeline) return;
    _owner->_upkeep.retain(next);
    _pipeline = next;
    _arguments.rewrite();
}

- (void)setBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset atIndex:(NSUInteger)index {
    AdrenoBuffer *bound = (AdrenoBuffer *)buffer;
    _owner->_upkeep.retain(bound);
    _arguments.setBuffer(bound, offset, index);
}
- (void)setBufferOffset:(NSUInteger)offset atIndex:(NSUInteger)index { _arguments.setBufferOffset(offset, index); }
- (void)setBuffers:(const id<MTLBuffer> __unsafe_unretained [])buffers offsets:(const NSUInteger[])offsets withRange:(NSRange)range {
    for (NSUInteger i = 0; i < range.length; i++) [self setBuffer:buffers[i] offset:offsets[i] atIndex:range.location + i];
}
- (void)setBytes:(const void *)bytes length:(NSUInteger)length atIndex:(NSUInteger)index {
    _arguments.setBytes(_owner->_upkeep.copy(bytes, length), index);
}
- (void)setTexture:(id<MTLTexture>)texture atIndex:(NSUInteger)index {
    AdrenoTexture *bound = (AdrenoTexture *)texture;
    _owner->_upkeep.retain(bound);
    _arguments.setTexture(bound, index);
}
- (void)setTextures:(const id<MTLTexture> __unsafe_unretained [])textures withRange:(NSRange)range {
    for (NSUInteger i = 0; i < range.length; i++) [self setTexture:textures[i] atIndex:range.location + i];
}
- (void)setSamplerState:(id<MTLSamplerState>)sampler atIndex:(NSUInteger)index {
    AdrenoSampler *bound = (AdrenoSampler *)sampler;
    if (bound) _owner->_upkeep.retain(bound);
    _arguments.setSampler(bound ? bound->_slot : 0, index);
}
- (void)setSamplerStates:(const id<MTLSamplerState> __unsafe_unretained [])samplers withRange:(NSRange)range {
    for (NSUInteger i = 0; i < range.length; i++) [self setSamplerState:samplers[i] atIndex:range.location + i];
}
- (void)setSamplerState:(id<MTLSamplerState>)sampler lodMinClamp:(float)min lodMaxClamp:(float)max atIndex:(NSUInteger)index {
    AdrenoSampler *bound = (AdrenoSampler *)sampler;
    if (bound) _owner->_upkeep.retain(bound);
    _arguments.setSampler(bound ? [bound slotWithLodMin:min max:max] : 0, index);
}
- (void)setSamplerStates:(const id<MTLSamplerState> __unsafe_unretained [])samplers
            lodMinClamps:(const float[])min
            lodMaxClamps:(const float[])max
               withRange:(NSRange)range {
    for (NSUInteger i = 0; i < range.length; i++)
        [self setSamplerState:samplers[i] lodMinClamp:min[i] lodMaxClamp:max[i] atIndex:range.location + i];
}
- (void)setThreadgroupMemoryLength:(NSUInteger)length atIndex:(NSUInteger)index { _arguments.setThreadgroupMemory(uint32_t(length), index); }

- (void)setStageInRegion:(MTLRegion)region {
    const uint32_t origin[] = {uint32_t(region.origin.x), uint32_t(region.origin.y), uint32_t(region.origin.z)};
    const uint32_t size[] = {uint32_t(region.size.width), uint32_t(region.size.height), uint32_t(region.size.depth)};
    std::ranges::copy(origin, _grid.origin);
    std::ranges::copy(size, _grid.size);
    _arguments.rewrite();
}

// ---- dispatching

// Brings a copy up to date, once: nothing but a dispatch of this encoder that has the rows as a buffer could change them after that.
- (void)refresh:(AdrenoTexture *)texture written:(bool)written __attribute__((objc_direct)) {
    if (!_copies.add(texture, written)) return;
    [texture refreshIn:_commands after:_owner->_hazards];
    _owner->_hazards.beginScope();
    _bound = nil;
    _arguments.rewrite();
}

- (void)dispatch:(const adreno::Dispatch &)asked indirect:(AdrenoBuffer *)indirect __attribute__((objc_direct)) {
    if (!_pipeline) return [_owner fail:@"a dispatch without a compute pipeline"];
    Hazards &hazards = _owner->_hazards;
    if (_arguments.changed()) _coded = [_pipeline pipelineForCodedTextures:_arguments.coded(_pipeline->_kernel.arguments) in:_owner];
    const uint32_t *size = asked.threadsPerThreadgroup;
    AdrenoComputePipeline *fitting = [_coded pipelineForThreadgroup:MTLSizeMake(size[0], size[1], size[2]) in:_owner];
    if (!fitting) return;
    const shader::Arguments &used = fitting->_kernel.arguments;

    _arguments.forEachCopy(used, [&](AdrenoTexture *__unsafe_unretained texture, bool written) { [self refresh:texture written:written]; });
    if (fitting != _bound) {
        vkCmdBindPipeline(_commands, VK_PIPELINE_BIND_POINT_COMPUTE, fitting->_pipeline);
        _arguments.rewrite();
    }
    _bound = fitting;
    if (_type == MTLDispatchTypeSerial) hazards.beginScope();
    _arguments.forEachMemory(used, [&](AdrenoMemory *__unsafe_unretained memory, bool written) {
        hazards.access(memory, bit(UnitCompute), written ? bit(UnitCompute) : 0);
    });
    hazards.access(_indirect);
    if (indirect) hazards.access(indirect->_memory, bit(UnitCommand), 0);
    record(_commands, hazards.take());

    if (used.readsGrid && memcmp(asked.threadsPerGrid, _grid.threads, sizeof _grid.threads)) {
        memcpy(_grid.threads, asked.threadsPerGrid, sizeof _grid.threads);
        _arguments.rewrite();
    }
    const uint32_t declared = (_bound->_threadgroupBytes + 15) & ~15u;
    if (_arguments.changed()) {
        const uint64_t record = _arguments.write(_owner->_upkeep, _bound->_kernel, &_grid, declared);
        vkCmdPushConstants(_commands, _device->_gpu->layout, VK_SHADER_STAGE_ALL, shader::recordAddressOffset(shader::Stage::Compute),
                           sizeof record, &record);
    }
    adreno::Dispatch dispatch = asked;
    dispatch.threadgroupBytes = declared + _arguments.threadgroupBytes(used);
    adreno::dispatch(_commands, dispatch);
}

- (void)dispatchThreadgroups:(MTLSize)threadgroups threadsPerThreadgroup:(MTLSize)threads {
    const adreno::Dispatch dispatch = {
        .threadsPerThreadgroup = {uint32_t(threads.width), uint32_t(threads.height), uint32_t(threads.depth)},
        .threadgroups = {uint32_t(threadgroups.width), uint32_t(threadgroups.height), uint32_t(threadgroups.depth)},
    };
    [self dispatch:dispatch indirect:nil];
}
- (void)dispatchThreads:(MTLSize)grid threadsPerThreadgroup:(MTLSize)threads {
    if (grid.width % threads.width == 0 && grid.height % threads.height == 0 && grid.depth % threads.depth == 0) {
        const MTLSize threadgroups = {grid.width / threads.width, grid.height / threads.height, grid.depth / threads.depth};
        return [self dispatchThreadgroups:threadgroups threadsPerThreadgroup:threads];
    }
    const adreno::Dispatch dispatch = {
        .threadsPerThreadgroup = {uint32_t(threads.width), uint32_t(threads.height), uint32_t(threads.depth)},
        .threadsPerGrid = {uint32_t(grid.width), uint32_t(grid.height), uint32_t(grid.depth)},
    };
    [self dispatch:dispatch indirect:nil];
}
- (void)dispatchThreadgroupsWithIndirectBuffer:(id<MTLBuffer>)buffer
                          indirectBufferOffset:(NSUInteger)offset
                         threadsPerThreadgroup:(MTLSize)threads {
    AdrenoBuffer *indirect = (AdrenoBuffer *)buffer;
    _owner->_upkeep.retain(indirect);
    const adreno::Dispatch dispatch = {
        .threadsPerThreadgroup = {uint32_t(threads.width), uint32_t(threads.height), uint32_t(threads.depth)},
        .indirect = indirect->_address + offset,
    };
    [self dispatch:dispatch indirect:indirect];
}

- (void)executeCommandsInBuffer:(id<MTLIndirectCommandBuffer>)buffer withRange:(NSRange)range {
    AdrenoIndirectCommands *commands = (AdrenoIndirectCommands *)buffer;
    _owner->_upkeep.retain((id)commands);
    const StageArguments arguments = _arguments;
    const shader::Grid grid = _grid;
    AdrenoComputePipeline *pipeline = _pipeline;
    if (![commands executeRange:range inComputeEncoder:self]) [self refuse:_cmd];
    _arguments = arguments;
    _grid = grid;
    _pipeline = pipeline;
    _arguments.rewrite();
}

// ---- what dispatches reach without being given it

- (void)reach:(AdrenoMemory *)memory written:(bool)written __attribute__((objc_direct)) {
    Access &access = _indirect[memory];
    access.reads = bit(UnitCompute);
    if (written) access.writes = bit(UnitCompute);
}
- (void)useResource:(id<MTLResource>)resource usage:(MTLResourceUsage)usage {
    if (![(id)resource isKindOfClass:AdrenoResource.class]) return _owner->_upkeep.retain((id)resource);
    AdrenoResource *used = (AdrenoResource *)resource;
    _owner->_upkeep.retain(used);
    if ([(id)used isKindOfClass:AdrenoTexture.class] && ((AdrenoTexture *)used)->_copied)
        [self refresh:(AdrenoTexture *)used written:usage & MTLResourceUsageWrite];
    [self reach:used->_memory written:usage & MTLResourceUsageWrite];
}
- (void)useResources:(const id<MTLResource> __unsafe_unretained [])resources count:(NSUInteger)count usage:(MTLResourceUsage)usage {
    for (NSUInteger i = 0; i < count; i++) [self useResource:resources[i] usage:usage];
}
- (void)useHeap:(id<MTLHeap>)heap {
    AdrenoHeap *used = (AdrenoHeap *)heap;
    _owner->_upkeep.retain(used, used->_retainer);
    [self reach:used->_memory written:false];
}
- (void)useHeaps:(const id<MTLHeap> __unsafe_unretained [])heaps count:(NSUInteger)count {
    for (NSUInteger i = 0; i < count; i++) [self useHeap:heaps[i]];
}
- (void)useResidencySet:(id<MTLResidencySet>)set { [_owner useResidencySet:set]; }
- (void)useResidencySets:(const id<MTLResidencySet> __unsafe_unretained [])sets count:(NSUInteger)count {
    [_owner useResidencySets:sets count:count];
}

// ---- order

- (void)waitFor:(Units)units before:(Units)work {
    _owner->_hazards.beginScope();
    _owner->_hazards.wait(units, work);
}
- (void)memoryBarrierWithScope:(MTLBarrierScope)scope { [self waitFor:bit(UnitCompute) before:bit(UnitCompute)]; }
- (void)memoryBarrierWithResources:(const id<MTLResource> __unsafe_unretained [])resources count:(NSUInteger)count {
    [self waitFor:bit(UnitCompute) before:bit(UnitCompute)];
}
- (void)barrierAfterQueueStages:(MTLStages)after beforeStages:(MTLStages)before { [self waitFor:everyUnit before:bit(UnitCommand) | bit(UnitCompute)]; }
- (void)waitForFence:(id<MTLFence>)fence { [_owner waitForFence:(AdrenoFence *)fence before:bit(UnitCommand) | bit(UnitCompute)]; }
- (void)updateFence:(id<MTLFence>)fence { [_owner updateFence:(AdrenoFence *)fence after:bit(UnitCompute)]; }
- (void)insertSplit {}
- (void)setThreadgroupPackingDisabled:(BOOL)disabled {}

REFUSED(executeCommandsInBuffer:(id<MTLIndirectCommandBuffer>)commands indirectBuffer:(id<MTLBuffer>)range indirectBufferOffset:(NSUInteger)offset)
REFUSED(setStageInRegionWithIndirectBuffer:(id<MTLBuffer>)buffer indirectBufferOffset:(NSUInteger)offset)
REFUSED(setImageblockWidth:(NSUInteger)width height:(NSUInteger)height)
REFUSED(sampleCountersInBuffer:(id<MTLCounterSampleBuffer>)buffer atSampleIndex:(NSUInteger)index withBarrier:(BOOL)barrier)

// The stride of a stage-in buffer is compiled into the function.
REFUSED(setBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset attributeStride:(NSUInteger)stride atIndex:(NSUInteger)index)
REFUSED(setBufferOffset:(NSUInteger)offset attributeStride:(NSUInteger)stride atIndex:(NSUInteger)index)
REFUSED(setBuffers:(const id<MTLBuffer> __unsafe_unretained [])buffers offsets:(const NSUInteger[])offsets
  attributeStrides:(const NSUInteger[])strides withRange:(NSRange)range)
REFUSED(setBytes:(const void *)bytes length:(NSUInteger)length attributeStride:(NSUInteger)stride atIndex:(NSUInteger)index)

REFUSED(setVisibleFunctionTable:(id<MTLVisibleFunctionTable>)table atBufferIndex:(NSUInteger)index)
REFUSED(setVisibleFunctionTables:(const id<MTLVisibleFunctionTable> __unsafe_unretained [])tables withBufferRange:(NSRange)range)
REFUSED(setIntersectionFunctionTable:(id<MTLIntersectionFunctionTable>)table atBufferIndex:(NSUInteger)index)
REFUSED(setIntersectionFunctionTables:(const id<MTLIntersectionFunctionTable> __unsafe_unretained [])tables withBufferRange:(NSRange)range)
REFUSED(setAccelerationStructure:(id<MTLAccelerationStructure>)structure atBufferIndex:(NSUInteger)index)

// Dispatches that run while, or if, a value in memory says so.
REFUSED(encodeStartWhile:(id<MTLBuffer>)buffer offset:(NSUInteger)offset comparison:(NSUInteger)comparison referenceValue:(uint32_t)value)
REFUSED(encodeStartIf:(id<MTLBuffer>)buffer offset:(NSUInteger)offset comparison:(NSUInteger)comparison referenceValue:(uint32_t)value)
- (BOOL)encodeEndWhile { return NO; }
- (BOOL)encodeEndIf { return NO; }

REFUSED(setToolsDispatchBufferSPI:(NSUInteger)buffer atIndex:(NSUInteger)index)
REFUSED_OBJECT(newKernelDebugInfo)

@end

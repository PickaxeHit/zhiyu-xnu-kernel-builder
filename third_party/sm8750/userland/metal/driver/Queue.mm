// SPDX-License-Identifier: BSD-2-Clause-Patent
#import "Queue.h"
#import "CommandBuffer.h"
#import "ResidencySet.h"
#import "Retirement.h"

#include <algorithm>
#include <memory>

namespace {

NSError *gpuIsGone() { return commandBufferError(MTLCommandBufferErrorDeviceRemoved, @"The GPU is gone"); }

struct QueueTimeline {
    adreno::Device *gpu;
    adreno::Queue *queue;
    uint64_t completed() const { return adreno::completed(queue); }
    bool lost() const { return adreno::lost(gpu); }
    void wait(uint64_t value) const { adreno::wait(gpu, queue, value, UINT64_MAX); }
    void submitNothing() const { adreno::submit(gpu, queue, {}, {}, {}, {}); }
};

struct Submitted {
    uint64_t first, value;                             // the queue's values of its first and its last job
    AdrenoCommandBuffer *commandBuffer;
    NSError *_Nullable refusal;                        // of the kernel's

    void finish(const QueueTimeline &timeline) {
        @autoreleasepool {
            NSError *error = refusal;
            const uint64_t fault = adreno::newestFault(timeline.queue);
            if (!error && timeline.completed() < value) error = gpuIsGone();
            else if (!error && fault >= first && fault <= value)
                error = commandBufferError(MTLCommandBufferErrorInternal, @"The GPU hung or faulted in this command buffer");
            [commandBuffer finishWithError:error];
        }
    }
};
using QueueRetirement = Retirement<QueueTimeline, Submitted>;

}  // namespace

@implementation AdrenoQueue {
    AdrenoDevice *__unsafe_unretained _device;
    adreno::Queue *_queue;
    std::shared_ptr<QueueRetirement> _retirement;
    std::atomic<uint32_t> _submissionsWanted;
    uint64_t _submitted;                               // the value of the last job
    dispatch_queue_t _handlers;                        // for scheduled handlers, once a client has some
    std::atomic<uint32_t> _handling;                   // command buffers that are there
    NSUInteger _priority, _backgroundPriority;
    NSMutableSet<AdrenoResidencySet *> *_residencySets;
}

- (instancetype)initWithDevice:(AdrenoDevice *)device descriptor:(MTLCommandQueueDescriptor *)descriptor {
    if (!(self = [super initWithDevice:device descriptor:descriptor]) || !(_queue = adreno::makeQueue(device->_gpu))) return nil;
    _device = device;
    _priority = 1;                                     // where the system's own queues start
    _backgroundPriority = 2;
    _residencySets = [NSMutableSet set];
    const QueueTimeline timeline = {device->_gpu, _queue};
    _retirement = std::make_shared<QueueRetirement>(timeline);
    // Handlers run on this thread, or on one that waits for a command buffer.
    startThread("Metal completion", [retirement = _retirement, timeline] {
        retirement->run();
        adreno::freeQueue(timeline.gpu, timeline.queue);
    });
    [device add:self];
    return self;
}

- (void)dealloc {
    if (_retirement) _retirement->stop();
}

- (id<MTLDevice>)device { return _device; }

- (id<MTLCommandBuffer>)commandBuffer {
    return [[AdrenoCommandBuffer alloc] initWithQueue:self device:_device retainedReferences:YES];
}
- (id<MTLCommandBuffer>)commandBufferWithUnretainedReferences {
    return [[AdrenoCommandBuffer alloc] initWithQueue:self device:_device retainedReferences:NO];
}

// ---- submitting

// The base class gives a commit to a dispatch queue. Here the committing thread submits, together with whatever others commit while it
// does; one that commits from a handler this calls goes on at once.
- (void)submitCommitted {
    if (_submissionsWanted.fetch_add(1) != 0) return;
    for (uint32_t served = 1; served; served = _submissionsWanted.fetch_sub(served) - served) [self _submitAvailableCommandBuffers];
}

- (void)commitCommandBuffer:(id<MTLCommandBuffer>)commandBuffer wake:(BOOL)wake {
    [super commitCommandBuffer:commandBuffer wake:NO];
    if (wake) [self submitCommitted];
}

- (BOOL)submitCommandBuffer:(id<MTLCommandBuffer>)commandBuffer {
    ((AdrenoCommandBuffer *)commandBuffer)->_waiter = pthread_self();
    [self submitCommitted];
    [commandBuffer waitUntilScheduled];
    return YES;
}

// Each surface once.
- (void)nameSurfacesOf:(AdrenoCommandBuffer *)commandBuffer in:(std::vector<adreno::SurfaceUse> &)uses {
    const auto name = [&](AdrenoMemory *memory, bool written) {
        if (!memory->_surface) return;
        const auto known = std::ranges::find(uses, memory->_allocation.memory, &adreno::SurfaceUse::surface);
        if (known == uses.end()) uses.push_back({memory->_allocation.memory, written});
        else known->written |= written;
    };
    commandBuffer->_hazards.forEach(name);
    const auto nameResident = [&](AdrenoMemory *memory) { name(memory, false); };
    for (AdrenoResidencySet *set : commandBuffer->_residencySets) [set forEachSurface:nameResident];
    @synchronized(_residencySets) {
        for (AdrenoResidencySet *set in _residencySets) [set forEachSurface:nameResident];
    }
}

- (void)tellScheduled:(AdrenoCommandBuffer *)commandBuffer since:(uint64_t)start error:(NSError *)refusal __attribute__((objc_direct)) {
    const uint64_t end = mach_absolute_time();
    NSError *error = refusal ?: commandBuffer->_failure;
    // Frames are presented in order, so none goes past one whose handlers have yet to run.
    if (commandBuffer.mayHandleHere && !_handling) return [commandBuffer didScheduleWithStartTime:start endTime:end error:error];
    if (!_handlers) {
        dispatch_queue_attr_t serial = dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0);
        _handlers = dispatch_queue_create("Metal scheduled handlers", serial);
    }
    _handling++;
    dispatch_async(_handlers, ^{
        [commandBuffer didScheduleWithStartTime:start endTime:end error:error];
        self->_handling--;
    });
}

- (void)submitCommandBuffers:(const id<MTLCommandBuffer> __unsafe_unretained *)commandBuffers count:(NSUInteger)count {
    struct {
        std::vector<VkCommandBuffer> commands;
        std::vector<adreno::SurfaceUse> surfaces;
        std::vector<adreno::EventPoint> waits, signals;
        std::vector<Submitted> finished;               // command buffers whose last commands these are
    } batch;
    const uint64_t start = mach_absolute_time();
    const auto submit = [&] {
        const uint64_t first = _submitted + 1;
        const uint64_t value = adreno::submit(_device->_gpu, _queue, batch.commands, batch.surfaces, batch.waits, batch.signals);
        NSError *refusal = nil;
        if (!value) {
            const bool lost = adreno::lost(_device->_gpu);
            refusal = lost ? gpuIsGone() : commandBufferError(MTLCommandBufferErrorNotPermitted, @"The GPU did not take the work");
            logRefusal(refusal.localizedDescription);
            for (const adreno::EventPoint &point : batch.signals) adreno::signal(_device->_gpu, point.event, point.value);
        }
        for (Submitted &one : batch.finished) {
            if (!one.first) one.first = first;
            one.value = one.commandBuffer->_value = value;
            one.refusal = refusal;
        }
        for (const Submitted &one : batch.finished) [self tellScheduled:one.commandBuffer since:start error:refusal];
        _retirement->push(std::move(batch.finished));
        if (!value)                                    // which no completed value will tell anyone of
            dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), [retirement = _retirement] { retirement->finishDone(); });
        batch = {};
        if (value) _submitted = value;
        return refusal;
    };
    for (NSUInteger i = 0; i < count; i++) {
        AdrenoCommandBuffer *commandBuffer = (AdrenoCommandBuffer *)commandBuffers[i];
        [commandBuffer close];
        uint64_t first = 0;                            // the value of its first job, when it takes several submissions
        bool named = false;                            // the batch has its surfaces
        const auto submitPart = [&] {
            if (!first) first = _submitted + 1;
            if (NSError *refusal = submit()) [commandBuffer failWith:refusal];
            named = false;
        };
        for (size_t s = 0; s < commandBuffer->_segments.size(); s++) {
            const Segment &segment = commandBuffer->_segments[s];
            // What came before a wait does not wait, not even to be called done.
            if (!segment.waits.empty() && !(batch.commands.empty() && batch.finished.empty())) {
                if (s) submitPart();
                else submit();
            }
            if (!named) [self nameSurfacesOf:commandBuffer in:batch.surfaces];
            named = true;
            if (segment.commands && !commandBuffer->_failure) batch.commands.push_back(segment.commands);
            batch.waits.insert(batch.waits.end(), segment.waits.begin(), segment.waits.end());
            batch.signals.insert(batch.signals.end(), segment.signals.begin(), segment.signals.end());
            const bool last = s + 1 == commandBuffer->_segments.size();
            if (last) batch.finished.push_back({.first = first, .commandBuffer = commandBuffer});
            if (segment.signals.empty()) continue;
            if (last) submit();
            else submitPart();
        }
    }
    if (!batch.finished.empty()) submit();
}

- (void)waitForValue:(uint64_t)value { _retirement->wait(value); }
- (uint64_t)newestValueUsing:(AdrenoMemory *)memory {
    return _retirement->newest([&](const Submitted &one) { return one.commandBuffer->_hazards.accessed(memory); });
}

// ---- what a queue is asked besides

- (NSUInteger)getGPUPriority { return _priority; }
- (NSUInteger)getBackgroundGPUPriority { return _backgroundPriority; }
// Kept, and nothing more: the GPU runs one job after the other.
- (BOOL)setGPUPriority:(NSUInteger)priority {
    _priority = priority;
    return YES;
}
- (BOOL)setGPUPriority:(NSUInteger)priority offset:(uint16_t)offset { return [self setGPUPriority:priority]; }
- (BOOL)setBackgroundGPUPriority:(NSUInteger)priority {
    _backgroundPriority = priority;
    return YES;
}
- (BOOL)setBackgroundGPUPriority:(NSUInteger)priority offset:(uint16_t)offset { return [self setBackgroundGPUPriority:priority]; }
- (BOOL)_setGPUPriority:(NSUInteger)priority backgroundPriority:(NSUInteger)background {
    return [self setGPUPriority:priority] && [self setBackgroundGPUPriority:background];
}
- (void)setCompletionQueue:(dispatch_queue_t)queue {}  // handlers run where a command buffer is found done, see Retirement

- (void)addResidencySet:(id<MTLResidencySet>)set {
    @synchronized(_residencySets) { [_residencySets addObject:(AdrenoResidencySet *)set]; }
}
- (void)addResidencySets:(const id<MTLResidencySet> __unsafe_unretained [])sets count:(NSUInteger)count {
    for (NSUInteger i = 0; i < count; i++) [self addResidencySet:sets[i]];
}
- (void)removeResidencySet:(id<MTLResidencySet>)set {
    @synchronized(_residencySets) { [_residencySets removeObject:(AdrenoResidencySet *)set]; }
}
- (void)removeResidencySets:(const id<MTLResidencySet> __unsafe_unretained [])sets count:(NSUInteger)count {
    for (NSUInteger i = 0; i < count; i++) [self removeResidencySet:sets[i]];
}

@end

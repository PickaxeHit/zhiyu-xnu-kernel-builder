// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "device.h"
#include "tu_cmd_buffer.h"

namespace adreno {

static void bindHeap(Device *d, VkCommandBuffer commands) {
    const VkDescriptorBufferBindingInfoEXT heap = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_BUFFER_BINDING_INFO_EXT,
        .address = heapAddress(d),
        .usage = VK_BUFFER_USAGE_RESOURCE_DESCRIPTOR_BUFFER_BIT_EXT | VK_BUFFER_USAGE_SAMPLER_DESCRIPTOR_BUFFER_BIT_EXT,
    };
    vkCmdBindDescriptorBuffersEXT(commands, 1, &heap);
    const uint32_t buffer = 0;
    const VkDeviceSize offset = 0;
    for (VkPipelineBindPoint point : {VK_PIPELINE_BIND_POINT_GRAPHICS, VK_PIPELINE_BIND_POINT_COMPUTE})
        vkCmdSetDescriptorBufferOffsetsEXT(commands, point, d->layout, 0, 1, &buffer, &offset);
}

VkCommandBuffer begin(Device *d, VkCommandBufferLevel level, const VkCommandBufferInheritanceInfo *inheritance) {
    const VkCommandBufferAllocateInfo info = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = state(d).commands,
                                              .level = level, .commandBufferCount = 1};
    VkCommandBuffer commands;
    {
        std::lock_guard lock(state(d).commandsMutex);
        if (vkAllocateCommandBuffers(d->handle, &info, &commands) != VK_SUCCESS)
            return VK_NULL_HANDLE;
    }
    VkCommandBufferUsageFlags usage = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    if (inheritance && vk_find_struct_const(inheritance->pNext, COMMAND_BUFFER_INHERITANCE_RENDERING_INFO))
        usage |= VK_COMMAND_BUFFER_USAGE_RENDER_PASS_CONTINUE_BIT;
    const VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO, .flags = usage, .pInheritanceInfo = inheritance};
    vkBeginCommandBuffer(commands, &begin);            // Turnip keeps a failure until the end
    bindHeap(d, commands);
    return commands;
}

void recycle(Device *d, VkCommandBuffer commands) {
    std::lock_guard lock(state(d).commandsMutex);
    vkFreeCommandBuffers(d->handle, state(d).commands, 1, &commands);
}

void dispatch(VkCommandBuffer commands, const Dispatch &work) {
    tu_cmd_buffer *cmd = tu_cmd_buffer_from_handle(commands);
    tu_dispatch_info info = {.unaligned = work.threadsPerGrid[0] != 0, .indirect = work.indirect, .shared_size = work.threadgroupBytes};
    for (int i = 0; i < 3; i++) {
        info.blocks[i] = info.unaligned ? work.threadsPerGrid[i] : work.threadgroups[i];
        info.local_size[i] = work.threadsPerThreadgroup[i];
    }
    TU_CALLX(cmd->device, tu_dispatch)(cmd, &info);
}

}  // namespace adreno

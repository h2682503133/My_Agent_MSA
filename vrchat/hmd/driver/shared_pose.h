// 驱动与外部控制程序共享的内存布局（C/C++ 与 Python 都要一致）
#pragma once
#include <cstdint>

#pragma pack(push, 1)
struct VrcHmdPose {
    volatile uint32_t seq;   // 写入序号，驱动可据此判断更新
    float px, py, pz;        // 位置（米，standing 空间）
    float qx, qy, qz, qw;    // 四元数（x,y,z,w）
    uint32_t connected;      // 1 = 姿态有效
    uint32_t _pad;
};
#pragma pack(pop)

// 共享内存名（Windows file mapping）
#define VRC_HMD_SHM_NAME "vrc_hmd_pose_v1"

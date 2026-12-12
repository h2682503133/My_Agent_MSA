// vrspace —— 通过 IVRChaperoneSetup 旋转/平移 SteamVR 的 play space。
//
// 原理：旋转 standing zero pose 后，HMD 在世界中的朝向随之改变；
//       VRChat 看到的是 HMD 姿态，于是角色的头/视线跟着转。
//
// 控制：UDP 127.0.0.1:5450，文本命令（每行一条）：
//       set yaw 30        累加偏航（度）
//       set pitch -10     累加俯仰（度）
//       set roll 0        累加翻滚（度）
//       move x y z        平移（米）
//       reset             恢复启动时保存的姿态
//       status            打印当前值
//
// 退出时自动恢复原始 standing zero pose。

#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>

#include <cmath>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "include/openvr.h"

#pragma comment(lib, "ws2_32.lib")

typedef void* (*PFN_VR_GetGenericInterface)(const char* pchInterfaceVersion, vr::EVRInitError* peError);
typedef void* (*PFN_VR_InitInternal)(vr::EVRInitError* peError, vr::EVRApplicationType eApplicationType);
typedef void (*PFN_VR_ShutdownInternal)();

static PFN_VR_ShutdownInternal g_shutdown = nullptr;

static void* g_chaperoneSetup = nullptr;

static vr::HmdMatrix34_t g_base{};       // 启动时保存的原始 standing 姿态
static vr::HmdMatrix34_t g_current{};    // 当前生效的 standing 姿态
static float g_yaw = 0.f, g_pitch = 0.f, g_roll = 0.f;
static float g_tx = 0.f, g_ty = 0.f, g_tz = 0.f;

static vr::HmdMatrix34_t matMul(const vr::HmdMatrix34_t& a, const vr::HmdMatrix34_t& b) {
    vr::HmdMatrix34_t r{};
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 4; ++j) {
            float s = 0.f;
            for (int k = 0; k < 3; ++k) s += a.m[i][k] * b.m[k][j];
            if (j == 3) s += a.m[i][3];
            r.m[i][j] = s;
        }
    }
    return r;
}

static vr::HmdMatrix34_t makeRotation(float yawDeg, float pitchDeg, float rollDeg, float tx, float ty, float tz) {
    const float d2r = 3.14159265358979323846f / 180.f;
    float cy = std::cos(yawDeg * d2r), sy = std::sin(yawDeg * d2r);
    float cp = std::cos(pitchDeg * d2r), sp = std::sin(pitchDeg * d2r);
    float cr = std::cos(rollDeg * d2r), sr = std::sin(rollDeg * d2r);

    // R = Ry * Rx * Rz
    vr::HmdMatrix34_t ry{};
    ry.m[0][0] = cy;  ry.m[0][2] = sy;
    ry.m[1][1] = 1.f;
    ry.m[2][0] = -sy; ry.m[2][2] = cy;

    vr::HmdMatrix34_t rx{};
    rx.m[0][0] = 1.f;
    rx.m[1][1] = cp; rx.m[1][2] = -sp;
    rx.m[2][1] = sp; rx.m[2][2] = cp;

    vr::HmdMatrix34_t rz{};
    rz.m[0][0] = cr; rz.m[0][1] = -sr;
    rz.m[1][0] = sr; rz.m[1][1] = cr;
    rz.m[2][2] = 1.f;

    vr::HmdMatrix34_t r = matMul(matMul(ry, rx), rz);
    r.m[0][3] = tx;
    r.m[1][3] = ty;
    r.m[2][3] = tz;
    return r;
}

struct ChaperoneSetupApi {
    bool (*commit)(void*, vr::EChaperoneConfigFile) = nullptr;
    bool (*getStanding)(void*, vr::HmdMatrix34_t*) = nullptr;
    void (*setStanding)(void*, const vr::HmdMatrix34_t*) = nullptr;
    void (*showWorkingSetPreview)(void*) = nullptr;
    void (*hideWorkingSetPreview)(void*) = nullptr;
    void (*revertWorkingCopy)(void*) = nullptr;
};

static ChaperoneSetupApi g_api;

static void* vcall(void* obj, size_t index) {
    void** vtable = *reinterpret_cast<void***>(obj);
    return vtable[index];
}

// IVRChaperoneSetup_006 的虚函数顺序（见 openvr.h）
enum : size_t {
    kIdx_CommitWorkingCopy = 0,
    kIdx_RevertWorkingCopy = 1,
    kIdx_GetWorkingPlayAreaSize = 2,
    kIdx_GetWorkingPlayAreaRect = 3,
    kIdx_GetWorkingCollisionBoundsInfo = 4,
    kIdx_GetLiveCollisionBoundsInfo = 5,
    kIdx_GetWorkingSeatedZeroPoseToRawTrackingPose = 6,
    kIdx_GetWorkingStandingZeroPoseToRawTrackingPose = 7,
    kIdx_SetWorkingPlayAreaSize = 8,
    kIdx_SetWorkingCollisionBoundsInfo = 9,
    kIdx_SetWorkingPerimeter = 10,
    kIdx_SetWorkingSeatedZeroPoseToRawTrackingPose = 11,
    kIdx_SetWorkingStandingZeroPoseToRawTrackingPose = 12,
    kIdx_ReloadFromDisk = 13,
    kIdx_GetLiveSeatedZeroPoseToRawTrackingPose = 15,
    kIdx_SetWorkingCollisionBoundsTagsInfo = 16,
    kIdx_GetLiveCollisionBoundsTagsInfo = 17,
    kIdx_SetWorkingPhysicalBoundsInfo = 18,
    kIdx_GetLivePhysicalBoundsInfo = 19,
    kIdx_ExportToDisk = 20,
    kIdx_GetLivePhysicalBoundsInfo2 = 21,
};

static void applyPose() {
    vr::HmdMatrix34_t rot = makeRotation(g_yaw, g_pitch, g_roll, g_tx, g_ty, g_tz);
    g_current = matMul(g_base, rot);

    using SetFn = void (*)(void*, const vr::HmdMatrix34_t*);
    SetFn setStanding = reinterpret_cast<SetFn>(vcall(g_chaperoneSetup, kIdx_SetWorkingStandingZeroPoseToRawTrackingPose));
    setStanding(g_chaperoneSetup, &g_current);

    using CommitFn = bool (*)(void*, vr::EChaperoneConfigFile);
    CommitFn commit = reinterpret_cast<CommitFn>(vcall(g_chaperoneSetup, kIdx_CommitWorkingCopy));
    commit(g_chaperoneSetup, vr::EChaperoneConfigFile_Live);

    printf("[vrspace] yaw=%.1f pitch=%.1f roll=%.1f t=(%.2f,%.2f,%.2f)\n",
           g_yaw, g_pitch, g_roll, g_tx, g_ty, g_tz);
    fflush(stdout);
}

static void restoreBase() {
    using SetFn = void (*)(void*, const vr::HmdMatrix34_t*);
    SetFn setStanding = reinterpret_cast<SetFn>(vcall(g_chaperoneSetup, kIdx_SetWorkingStandingZeroPoseToRawTrackingPose));
    setStanding(g_chaperoneSetup, &g_base);
    using CommitFn = bool (*)(void*, vr::EChaperoneConfigFile);
    CommitFn commit = reinterpret_cast<CommitFn>(vcall(g_chaperoneSetup, kIdx_CommitWorkingCopy));
    commit(g_chaperoneSetup, vr::EChaperoneConfigFile_Live);
    printf("[vrspace] 已恢复原始姿态\n");
}

int main(int argc, char** argv) {
    int port = 5450;

    // 加载 openvr_api.dll
    const char* dllCandidates[] = {
        "C:\\Program Files (x86)\\Steam\\steamapps\\common\\SteamVR\\bin\\win64\\openvr_api.dll",
        "openvr_api.dll",
    };
    HMODULE mod = nullptr;
    for (const char* c : dllCandidates) {
        mod = LoadLibraryA(c);
        if (mod) break;
    }
    if (!mod) {
        printf("找不到 openvr_api.dll\n");
        return 1;
    }

    auto getInterface = reinterpret_cast<PFN_VR_GetGenericInterface>(GetProcAddress(mod, "VR_GetGenericInterface"));
    if (!getInterface) {
        printf("openvr_api.dll 里没有 VR_GetGenericInterface\n");
        return 1;
    }

    auto initInternal = reinterpret_cast<PFN_VR_InitInternal>(GetProcAddress(mod, "VR_InitInternal"));
    g_shutdown = reinterpret_cast<PFN_VR_ShutdownInternal>(GetProcAddress(mod, "VR_ShutdownInternal"));
    if (!initInternal) {
        printf("openvr_api.dll 里没有 VR_InitInternal\n");
        return 1;
    }
    vr::EVRInitError err = vr::VRInitError_None;
    initInternal(&err, vr::VRApplication_Background);
    if (err != vr::VRInitError_None) {
        printf("VR_InitInternal 失败（err=%d），SteamVR 起了吗？\n", (int)err);
        return 1;
    }

    g_chaperoneSetup = getInterface(vr::IVRChaperoneSetup_Version, &err);
    if (!g_chaperoneSetup) {
        printf("拿不到 IVRChaperoneSetup（err=%d），SteamVR 起了吗？\n", (int)err);
        return 1;
    }

    using GetFn = bool (*)(void*, vr::HmdMatrix34_t*);
    GetFn getStanding = reinterpret_cast<GetFn>(vcall(g_chaperoneSetup, kIdx_GetWorkingStandingZeroPoseToRawTrackingPose));
    if (!getStanding(g_chaperoneSetup, &g_base)) {
        printf("读取当前 standing zero pose 失败\n");
        return 1;
    }
    g_current = g_base;
    printf("[vrspace] 已保存原始姿态，监听 UDP 127.0.0.1:%d\n", port);
    fflush(stdout);

    WSADATA wsa{};
    WSAStartup(MAKEWORD(2, 2), &wsa);
    SOCKET sock = socket(AF_INET, SOCK_DGRAM, 0);
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons((u_short)port);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    if (bind(sock, (sockaddr*)&addr, sizeof(addr)) != 0) {
        printf("UDP 端口 %d 绑定失败\n", port);
        return 1;
    }

    char buf[512];
    for (;;) {
        int n = recvfrom(sock, buf, sizeof(buf) - 1, 0, nullptr, nullptr);
        if (n <= 0) continue;
        buf[n] = 0;
        std::string line(buf);
        while (!line.empty() && (line.back() == '\n' || line.back() == '\r')) line.pop_back();

        if (line == "reset") {
            g_yaw = g_pitch = g_roll = 0.f;
            g_tx = g_ty = g_tz = 0.f;
            applyPose();
        } else if (line == "status") {
            printf("[vrspace] status yaw=%.1f pitch=%.1f roll=%.1f t=(%.2f,%.2f,%.2f)\n",
                   g_yaw, g_pitch, g_roll, g_tx, g_ty, g_tz);
            fflush(stdout);
        } else if (line.rfind("set ", 0) == 0) {
            char axis[16];
            float v = 0.f;
            if (sscanf(line.c_str() + 4, "%15s %f", axis, &v) == 2) {
                if (!strcmp(axis, "yaw")) g_yaw += v;
                else if (!strcmp(axis, "pitch")) g_pitch += v;
                else if (!strcmp(axis, "roll")) g_roll += v;
                applyPose();
            }
        } else if (line.rfind("move ", 0) == 0) {
            float x = 0, y = 0, z = 0;
            if (sscanf(line.c_str() + 5, "%f %f %f", &x, &y, &z) == 3) {
                g_tx += x; g_ty += y; g_tz += z;
                applyPose();
            }
        }
    }

    restoreBase();
    return 0;
}

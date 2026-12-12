// vrc-hmd —— 最小 OpenVR 虚拟 HMD 驱动。
//
// 目的：HMD 姿态（位置 + 朝向）每帧从共享内存读取，于是外部程序可以实时
// 控制“头部”的抬头/低头/转身；这是 OSC / chaperone 都做不到的。
//
// 共享内存：vrc_hmd_pose_v1（见 shared_pose.h），由 control.py 写入。

#include <windows.h>

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <string>
#include <thread>

#include "openvr_driver.h"
#include "shared_pose.h"

using namespace vr;

static const char* kDriverId = "vrc-hmd";
static const char* kSerial = "VrcHmd-1";
static const char* kModel = "Vrc HMD";

static HANDLE g_shm = nullptr;
static VrcHmdPose* g_poseView = nullptr;
static std::atomic<bool> g_running{false};
static std::thread g_poseThread;
static uint32_t g_hmdId = k_unTrackedDeviceIndexInvalid;
static bool g_pendingAdd = false;

static void logLine(const char* fmt, ...) {
    char buf[1024];
    va_list args;
    va_start(args, fmt);
    vsnprintf(buf, sizeof(buf), fmt, args);
    va_end(args);
    if (auto logging = VRDriverLog()) logging->Log(buf);
}

// ─── 姿态 ────────────────────────────────────────────────────────────

static DriverPose_t defaultPose() {
    DriverPose_t pose{};
    pose.poseIsValid = true;
    pose.result = TrackingResult_Running_OK;
    pose.deviceIsConnected = true;
    pose.qWorldFromDriverRotation.w = 1.0;
    pose.qDriverFromHeadRotation.w = 1.0;
    pose.qRotation.w = 1.0;
    return pose;
}

static bool readShared(VrcHmdPose& out) {
    if (!g_poseView) return false;
    memcpy(&out, g_poseView, sizeof(VrcHmdPose));
    return out.connected != 0;
}

// ─── 设备 ────────────────────────────────────────────────────────────

class VrcHmdDevice : public ITrackedDeviceServerDriver, public IVRDisplayComponent {
public:
    EVRInitError Activate(uint32_t unObjectId) override {
        g_hmdId = unObjectId;
        auto props = VRProperties();
        props->SetStringProperty(unObjectId, Prop_SerialNumber_String, kSerial);
        props->SetStringProperty(unObjectId, Prop_ModelNumber_String, kModel);
        props->SetStringProperty(unObjectId, Prop_TrackingSystemName_String, "vrc");
        props->SetStringProperty(unObjectId, Prop_ManufacturerName_String, "vrc-pilot");
        props->SetStringProperty(unObjectId, Prop_RenderModelName_String, "generic_hmd");
        props->SetInt32Property(unObjectId, Prop_DeviceClass_Int32, (int32_t)TrackedDeviceClass_HMD);
        props->SetBoolProperty(unObjectId, Prop_WillDriftInYaw_Bool, false);
        props->SetBoolProperty(unObjectId, Prop_IsOnDesktop_Bool, false);
        props->SetBoolProperty(unObjectId, Prop_DeviceProvidesBatteryStatus_Bool, false);
        props->SetFloatProperty(unObjectId, Prop_UserIpdMeters_Float, 0.063f);
        props->SetFloatProperty(unObjectId, Prop_UserHeadToEyeDepthMeters_Float, 0.0f);
        props->SetFloatProperty(unObjectId, Prop_DisplayFrequency_Float, 90.0f);
        props->SetFloatProperty(unObjectId, Prop_SecondsFromVsyncToPhotons_Float, 0.0111f);
        props->SetInt32Property(unObjectId, Prop_EdidVendorID_Int32, 0x2D63);
        props->SetInt32Property(unObjectId, Prop_EdidProductID_Int32, 0x1561);
        props->SetBoolProperty(unObjectId, Prop_ContainsProximitySensor_Bool, false);
        props->SetBoolProperty(unObjectId, Prop_DeviceIsWireless_Bool, false);
        props->SetBoolProperty(unObjectId, Prop_DeviceCanPowerOff_Bool, false);
        props->SetBoolProperty(unObjectId, Prop_HasDisplayComponent_Bool, true);
        props->SetBoolProperty(unObjectId, Prop_HasCameraComponent_Bool, false);
        props->SetBoolProperty(unObjectId, Prop_HasDriverDirectModeComponent_Bool, false);

        logLine("[vrc-hmd] HMD 已激活 id=%u", unObjectId);
        return VRInitError_None;
    }

    void Deactivate() override { g_hmdId = k_unTrackedDeviceIndexInvalid; }

    void EnterStandby() override {}

    void* GetComponent(const char* pchComponentNameAndVersion) override {
        if (pchComponentNameAndVersion &&
            !_strnicmp(pchComponentNameAndVersion, "IVRDisplayComponent", 19)) {
            return static_cast<IVRDisplayComponent*>(this);
        }
        return nullptr;
    }

    void DebugRequest(const char*, char*, uint32_t) override {}

    DriverPose_t GetPose() override { return currentPose(); }

    static DriverPose_t currentPose() {
        DriverPose_t pose = defaultPose();
        VrcHmdPose shared{};
        if (readShared(shared)) {
            pose.vecPosition[0] = shared.px;
            pose.vecPosition[1] = shared.py;
            pose.vecPosition[2] = shared.pz;
            pose.qRotation.x = shared.qx;
            pose.qRotation.y = shared.qy;
            pose.qRotation.z = shared.qz;
            pose.qRotation.w = shared.qw;
            // 归一化，避免外部写入无效四元数导致画面乱转
            double n = std::sqrt(pose.qRotation.x * pose.qRotation.x +
                                 pose.qRotation.y * pose.qRotation.y +
                                 pose.qRotation.z * pose.qRotation.z +
                                 pose.qRotation.w * pose.qRotation.w);
            if (n > 1e-6) {
                pose.qRotation.x /= n; pose.qRotation.y /= n;
                pose.qRotation.z /= n; pose.qRotation.w /= n;
            } else {
                pose.qRotation.w = 1.0;
            }
        } else {
            // 没有外部控制时：站在原点 1.6m 处、朝正前方
            pose.vecPosition[0] = 0.0f;
            pose.vecPosition[1] = 1.6f;
            pose.vecPosition[2] = 0.0f;
        }
        return pose;
    }

    // ── IVRDisplayComponent ────────────────────────────────────────
    void GetWindowBounds(int32_t* pnX, int32_t* pnY, uint32_t* pnWidth, uint32_t* pnHeight) override {
        *pnX = 0; *pnY = 0; *pnWidth = 960; *pnHeight = 540;
    }

    bool IsDisplayOnDesktop() override { return false; }
    bool IsDisplayRealDisplay() override { return false; }

    void GetRecommendedRenderTargetSize(uint32_t* pnWidth, uint32_t* pnHeight) override {
        *pnWidth = 1280; *pnHeight = 720;
    }

    void GetEyeOutputViewport(EVREye eEye, uint32_t* pnX, uint32_t* pnY,
                              uint32_t* pnWidth, uint32_t* pnHeight) override {
        *pnWidth = 640; *pnHeight = 720;
        *pnX = (eEye == Eye_Left) ? 0 : 640;
        *pnY = 0;
    }

    void GetProjectionRaw(EVREye, float* pfLeft, float* pfRight,
                          float* pfTop, float* pfBottom) override {
        *pfLeft = -1.0f; *pfRight = 1.0f; *pfTop = -1.0f; *pfBottom = 1.0f;
    }

    bool ComputeInverseDistortion(HmdVector2_t* pResult, EVREye, uint32_t,
                                  float fU, float fV) override {
        if (pResult) { pResult->v[0] = fU; pResult->v[1] = fV; }
        return true;
    }

    DistortionCoordinates_t ComputeDistortion(EVREye, float fU, float fV) override {
        DistortionCoordinates_t c{};
        c.rfRed[0] = fU; c.rfRed[1] = fV;
        c.rfGreen[0] = fU; c.rfGreen[1] = fV;
        c.rfBlue[0] = fU; c.rfBlue[1] = fV;
        return c;
    }
};

static VrcHmdDevice g_device;

// ─── Provider ────────────────────────────────────────────────────────

class VrcHmdProvider : public IServerTrackedDeviceProvider {
public:
    EVRInitError Init(IVRDriverContext* pDriverContext) override {
        VR_INIT_SERVER_DRIVER_CONTEXT(pDriverContext);

        // 共享内存（驱动创建；外部程序用同名映射连接）
        g_shm = CreateFileMappingA(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE,
                                  0, sizeof(VrcHmdPose), VRC_HMD_SHM_NAME);
        if (g_shm) {
            g_poseView = static_cast<VrcHmdPose*>(MapViewOfFile(
                g_shm, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(VrcHmdPose)));
            if (g_poseView) {
                g_poseView->connected = 0;
                g_poseView->py = 1.6f;
                g_poseView->qw = 1.0f;
            }
        }
        if (!g_poseView) logLine("[vrc-hmd] 共享内存创建失败");

        auto host = VRServerDriverHost();
        if (!host) {
            logLine("[vrc-hmd] 拿不到 VRServerDriverHost");
            return VRInitError_Init_NotInitialized;
        }

        // 设备在 RunFrame 里添加（部分 SteamVR 版本要求 Init 返回后再加）
        g_pendingAdd = true;

        g_running = true;
        g_poseThread = std::thread([] {
            while (g_running) {
                if (VRServerDriverHost() && g_hmdId != k_unTrackedDeviceIndexInvalid) {
                    DriverPose_t p = VrcHmdDevice::currentPose();
                    VRServerDriverHost()->TrackedDevicePoseUpdated(
                        g_hmdId, p, sizeof(DriverPose_t));
                }
                Sleep(11);   // ≈90Hz
            }
        });

        logLine("[vrc-hmd] 初始化完成");
        return VRInitError_None;
    }

    void Cleanup() override {
        g_running = false;
        if (g_poseThread.joinable()) g_poseThread.join();
        if (g_poseView) { UnmapViewOfFile(g_poseView); g_poseView = nullptr; }
        if (g_shm) { CloseHandle(g_shm); g_shm = nullptr; }
        VR_CLEANUP_SERVER_DRIVER_CONTEXT();
    }

    const char* const* GetInterfaceVersions() override {
        static const char* versions[] = { IServerTrackedDeviceProvider_Version, nullptr };
        return versions;
    }

    void RunFrame() override {
        if (g_pendingAdd) {
            g_pendingAdd = false;
            auto host = VRServerDriverHost();
            if (host) {
                bool added = host->TrackedDeviceAdded(kSerial, TrackedDeviceClass_HMD, &g_device);
                logLine("[vrc-hmd] (RunFrame) TrackedDeviceAdded -> %s", added ? "ok" : "FAILED");
            }
        }
    }
    void EnterStandby() override {}
    void LeaveStandby() override {}
    bool ShouldBlockStandbyMode() override { return false; }

    const char* GetId() { return kDriverId; }
};

static VrcHmdProvider g_provider;

extern "C" __declspec(dllexport) void* HmdDriverFactory(const char* pInterfaceName, int* pReturnCode) {
    if (0 == strcmp(IServerTrackedDeviceProvider_Version, pInterfaceName)) {
        return &g_provider;
    }
    if (pReturnCode) *pReturnCode = VRInitError_Init_InterfaceNotFound;
    return nullptr;
}

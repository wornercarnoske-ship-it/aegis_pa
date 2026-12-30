---
category: firmware
description: 软件与固件OTA更新、眼镜内置Wi-Fi用途，以及Unable to Transfer、Unable to Join Network（含是否关闭VPN、停止通话或音乐）、Unable to Install等升级报错
---

## 软件更新与Wi-Fi {#firmware_ota}
别名：怎么升级、系统更新、眼镜能连Wi-Fi吗

软件通过OTA更新，内置2.4GHz Wi-Fi仅用于固件更新，眼镜不能通过它直接连接日常Wi-Fi网络；更新时保持手机网络稳定、电量充足，并让Halliday App保持前台运行。

## Unable to Transfer {#firmware_unable_transfer}
别名：传输失败、卡在更新页

仅在App提示该错误且眼镜卡在更新页时，长按电源键约12秒强制重启。完全关闭再打开App，重连后进入Firmware Update重试，全程保持App前台；无线干扰可能导致需要重试。

## Unable to Join Network {#firmware_unable_join}
别名：连不上眼镜Wi-Fi、传输失败

Unable to Join Network或连接眼镜Wi-Fi后传输失败：先关闭VPN，结束通话或停止音乐播放。强制重启眼镜，完全关闭App并重启手机；重新打开Halliday G2 App，等眼镜连接后重试Firmware Update，全程保持App前台。

## Unable to Install {#firmware_unable_install}
别名：升级成功但提示失败、安装失败

眼镜升级成功但App提示Unable to Install：先下拉刷新Device页，显示Up to date即停止；未恢复则在蓝牙中忽略眼镜，再刷新。仍无效才在App和眼镜两端执行Unpair & Reset后重配，此步会重置设备；iOS重配前还需在蓝牙中忽略眼镜。保留先后顺序、停止条件和重置提示，不把恢复出厂作为首选步骤。

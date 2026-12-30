---
category: features
description: 翻译与字幕、Cheatsheet提词、日历与Dashboard日程、手机通知显示与提示音、勿扰；不含Meeting Flow会议功能（见 meeting_flow），不含摄像头、识别文字和导航（见 overview）
---

## 翻译与字幕 {#features_translation}
别名：实时翻译、支持哪些语言、翻译延迟、字幕、粤语、界面语言

支持45+语言，包括英语、中文、日语、韩语和西班牙语，完整列表以官网为准；实时翻译通常约3秒显示在视野中，实际延迟受网络和翻译环境影响；Meeting Flow支持实时逐字字幕和目标语种翻译；字幕速度能否调节未确认。日文等系统界面语种以及粤语翻译是否支持未确认，不得由中文或45+语言推断。翻译语言不等于系统界面语言。

## Cheatsheet {#features_cheatsheet}
别名：提词器、演讲稿、导入文本

可在App中手动输入、粘贴文本或导入TXT，保存后自动同步至眼镜；支持手动滚动、自动滚动和修改标题，暂不支持调整字体大小和行间距；单篇最多10,000字符，最多存储255个文件。

## Cheatsheet同步失败 {#features_cheatsheet_sync}
别名：Some Cheatsheet files failed to sync、提词同步失败

先确认手机与眼镜已连接。存储空间不足也可能导致同步失败，可删除部分已有Cheatsheet文件后再尝试创建新的文件；这是排障建议，不声称已经替用户删除。

## 日历与Dashboard {#features_calendar}
别名：日程、行程、Google日历、Outlook、提醒、闹钟

授予日历权限后，Dashboard可显示手机原生日历中今天和明天最多三条即将发生的日程，包括时间和标题。眼镜不直接同步第三方日历App；Google Calendar、Outlook Calendar等日程需先同步至手机原生日历，才能在眼镜上显示。通用闹钟和未连接手机时的提醒能力尚未确认，不能断言支持或不支持。日历或会议提醒不等于通用闹钟。

## Dashboard日程不显示 {#features_calendar_missing}
别名：日程不显示、看不到日程

检查手机原生日历今天或明天的日程，等待新日程同步。在系统App权限中允许日历访问，iOS需完整访问；iOS若无日历权限选项，在App的Dashboard＞Feature Card取消再勾选Schedule，并在弹窗中允许访问。

## 手机通知 {#features_notification}
别名：消息提醒、微信消息、通知

支持显示手机通知，需相应手机权限与连接。

## Android通知不显示 {#features_notification_android}
别名：安卓收不到通知

在App的Me＞App Access检查Notifications on Glasses，并允许系统通知访问。权限按钮跳错页面时，手动进入手机通知访问设置并允许Halliday G2，各品牌路径不同；权限已全开时可重启手机。

## iOS通知不显示 {#features_notification_ios}
别名：iPhone收不到通知

进入iPhone设置＞蓝牙＞Halliday-G2-xxxx，开启共享系统通知。没有此选项时，先忽略眼镜设备，关闭再开启蓝牙；回App的Device页下拉刷新，出现配对弹窗时点Pair，再回蓝牙设置检查共享系统通知。

## 通知提示音与勿扰 {#features_notification_sound}
别名：通知没声音、勿扰模式还响

- 通知弹出但无声：通知提示音跟随手机设置，手机静音时眼镜只显示通知弹窗，不播放通知提示音。
- 勿扰模式仍有声音：眼镜勿扰会抑制运营商来电的弹窗或铃声；通知提示音仍由手机控制，手机设为静音时眼镜也不播放通知提示音。勿扰、手机静音和Stealth Mode不能当作同一功能。

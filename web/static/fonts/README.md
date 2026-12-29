# 本機字型

內網主機連不到外網，所以字型放在專案裡，不從 Google Fonts 載入。

| 字型 | 版本 | 用途 | 授權 |
|---|---|---|---|
| Inter（400、500、600、700、800） | `@fontsource/inter` 5.3.0 | 介面文字（拉丁字母、數字） | SIL OFL 1.1（`LICENSE-Inter.txt`） |
| JetBrains Mono（400、500、600） | `@fontsource/jetbrains-mono` 5.3.0 | 數字、識別字、時間、log | SIL OFL 1.1（`LICENSE-JetBrainsMono.txt`） |

只放 `latin` 子集（基本拉丁字母與數字）。中文字不在這些檔案裡，由字型堆疊的後備字型負責（Microsoft JhengHei、PingFang TC、Noto Sans TC）。

更新方式：從 npm 下載新版 `@fontsource/inter`、`@fontsource/jetbrains-mono`，把 `files/*-latin-<字重>-normal.woff2` 複製進來，並同步更新上表的版本。

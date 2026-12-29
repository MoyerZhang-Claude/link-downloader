# Link Downloader · 链接解析下载器

[简体中文](../README.md) · [Download](https://github.com/MoyerZhang-Claude/link-downloader/releases/latest) · [First download](#first-download) · [Troubleshooting](#troubleshooting) · [Developer guide](Development.md)

Link Downloader is a free, open-source app for Windows and Android. Paste a share link to see the available video qualities, images or files, then choose what to save. You can also import a QR code from a screenshot or open a torrent file.

The interface is in Chinese. This guide pairs the labels you see with their English meanings. See [what changed in 2.9.8](#whats-new-in-298) or read the [full release notes in Chinese](../发布说明/2.9.8.md).

Use the app only for content you own or have explicit permission to download. Read the [terms and disclaimer](../README.md#使用条款与免责声明) before using it. DRM-protected content and material your account cannot access are unsupported.

## Install

Open the [latest release](https://github.com/MoyerZhang-Claude/link-downloader/releases/latest) and choose one file under **Assets**. Replace `x.x.x` with the version shown there.

| Platform | File | How to start |
| --- | --- | --- |
| Windows 10 or 11 | `LinkDownloader-x.x.x-windows-setup.exe` | Run the installer, then open **链接解析下载器** from Start. |
| Windows portable | `LinkDownloader-x.x.x-windows.zip` | Extract the whole archive into a new folder. Keep the support folders next to `LinkDownloader.exe` and run it. |
| Android 10 or newer, 64-bit ARM | `LinkDownloader-x.x.x-android.apk` | Open the APK on your phone. If prompted, check the source before allowing installation. |

The Windows editions share settings and sign-ins for the current Windows user. When updating the portable edition, extract the new archive into its own folder. [Community ports](../README.md#社区移植) for other systems have separate maintainers.

## First download

1. Open a single post, video or shared folder you can access. Use **分享 → 复制链接** (Share → Copy link). You can copy the whole share message, including the link and extraction code.
2. On Windows, paste into the main box and press **Enter**. On Android, tap the clipboard button or use the system Share menu and choose **链接解析下载器** or **解析下载**. The app reads the link and shows a result card. This step is called **解析**.
3. Pick **清晰度** (quality) for a video or tick the files you want in a shared folder. Select **下载** (Download). Open the **下载** page to track, pause or retry tasks.

| Where to look | Default location |
| --- | --- |
| Windows | The `链接解析下载器` subfolder of your Windows Downloads folder, even if you moved it to another drive. The folder button below the input box opens the current location. |
| Android videos and files | `Download/链接解析下载器` in the Files app. Look inside `网盘` for cloud shares, `BT 种子` for torrents and `Telegram` for Telegram downloads. |
| Android photo posts | Open Gallery and find the album under **链接解析下载器**. |

If you changed the destination, check **设置 → 下载** (Settings → Downloads). Windows can sort files into subfolders by site and creator.

## What you can import

- **Videos and photo posts.** Supported sites include Bilibili, Douyin, YouTube, X and Instagram. Available options vary by site and account. Look for **仅音频** (audio only), **字幕** (subtitles) and **封面** (cover). The scissors button lets you select a clip.
- **Cloud shares.** Baidu, Quark, 123 Cloud, MEGA and PikPak have different sign-in and storage requirements. **提取码** means the share's extraction code. Some services ask you to sign in before downloading even when you can browse the files. Some downloads temporarily save a copy to your own cloud storage. Check the [provider notes](功能说明.md#网盘分享) before starting a large batch.
- **QR images.** On Windows paste a screenshot with **Ctrl+V** or drag the image into the app. On Android select **+ → 扫二维码 / 识别图片** (Scan or choose an image). Enter any code printed next to the QR image if prompted. Keep account sign-in QR codes private.
- **Bilibili galleries.** Paste a creator's profile and choose **图文投稿** to browse image posts. Use **继续读** for the next page or **读取剩余全部** to load the rest. Turn off **解析完自动下载** to pick individual images before downloading. **详细信息 → 文字内容** shows the post text.
- **[Pixiv](#pixiv).** Sign in through the app to save original illustrations, manga pages and novels. Paste a creator's profile to select several works at once.
- **Torrents.** Paste a magnet link or use **+** to open a `.torrent` file. Local BT is the default. **迅雷云盘解析** sends the BTIH to your signed-in Xunlei account for a preview. Check **以后优先用迅雷云盘解析磁链** to use this preview automatically for future BTIH magnets. Previewing does not save files.
- **Saving a magnet.** Select files and click **存云盘并下载**. Xunlei saves the whole torrent to `PanDL磁力下载` using your cloud storage and quota. The app downloads and verifies only your selection and keeps the cloud copy. For a cloud copy alone, click **存到迅雷云盘**. You can use **下载到本机** later.
- **External downloaders.** **其他应用打开** sends a magnet link to another app. On Windows, use the default app or choose an installed download client's `.exe` for this link only. On Android, pick an app from the system list.
- **Telegram.** Sign in within the app, including for public channels. Private messages and groups require access through your own account. Attachments in channels, groups and bot chats can be downloaded whenever your account can view them. In one-to-one chats, if the other person has protected the whole chat, the app says it cannot be saved. If only some messages are protected, those are marked **受保护**: you can see the details but not save them. Messages set to auto-delete are not listed.

## Pixiv

Paste a Pixiv link on Windows or Android. Follow the sign-in prompt, finish verification on the Pixiv page and select **完成** (Done). After switching accounts, paste the link again. Open **详细信息** (Details) on a work's card to see its tags and description when available.

**Browse a creator's profile.** In **选择作品** (Choose works), switch between **插画·漫画** (illustrations and manga), **精选** (the creator's picks), **小说** (novels), **公开画作收藏** (public artwork bookmarks) and **公开小说收藏** (public novel bookmarks). The creator's novels list groups chapters by series. Bookmarks keep the individual story or chapter. Select **继续读** to load another page or **读取剩余全部** to load the rest. Search by title among the loaded works. **全选** selects the current matches. Your selections carry over between public lists.

**Choose whole works or individual pages.** Public lists default to **解析完自动下载** (download automatically). With this on, **加入解析** starts downloading the selected works as soon as they are ready. To pick pages, turn it off first. Then open the thumbnail strip on each result card. Each artwork gets its own `Title [Pixiv ID]` folder, even for a single image. File names retain the original page numbers, so page 7 might be `007.png`. Only originals your account can view are supported. Animated works are skipped.

**Private bookmarks.** Open your own profile to see **我的私密画作收藏** (My private artwork bookmarks) and **我的私密小说收藏** (My private novel bookmarks). Entering, switching between or leaving these lists clears the current selection. Automatic downloads are off by default here. Switching accounts clears the previous account's private lists.

**Novels.** A work link saves one story or one chapter. For a full series, select **解析整本** (Load full series) on a chapter card or paste the series link. On the series card choose **下载** on Windows or **下载 TXT** on Android. The app combines the published chapters in reading order into one UTF-8 text file. It includes the tags and description when available and uses markers or links for illustrations. Only free, public text is supported. Chapters your account cannot open (private, friends-only or hidden R-18 works) are skipped. The card shows how many, and the text file marks where they belong. A lost connection, an expired sign-in or a changed chapter list stops the download without saving an incomplete book.

## What's new in 2.9.8

- **Pixiv.** Save original illustrations and manga pages, pick works from a creator's profile and store novels as text files. If your account cannot open some chapters of a series, the app saves the others and lists what is missing. See [Pixiv](#pixiv).
- **Douyin.** The quality list now includes the 2K, 4K and 60 fps versions a creator uploaded, without signing in. Comment downloads can include replies once you sign in: choose **楼中楼** (Replies) in the **抓取评论** (Save comments) window.
- **Bilibili profiles** have a **图文投稿** (Image posts) tab for downloading galleries and articles in bulk.
- **Magnet links** can go through your own Xunlei Cloud account. The whole torrent is saved to your cloud storage and only the files you tick are downloaded to the device. Xunlei reserves its high-speed traffic for its own apps.
- **Telegram** attachments in channels, groups and bot chats can be downloaded whenever your account can view them. Messages with an auto-delete timer go first.
- **Downloads** no longer hang at 99% when a site or proxy is slow to respond, and they recover better on weak networks. Saving part of a video no longer stalls or reports an incomplete file as finished.
- **Android** sign-in pages explain why they failed to load. Tap **重新加载** (Reload) or pull down to try again.

## What's new in 2.9.7

- **UC Drive (UC网盘)** supports sign-in with a QR code from UC Browser or through the UC website. Once signed in, you can download directly. If a share QR code contains only a link, enter the extraction code from the original message.
- **Xunlei Cloud Drive (迅雷云盘)** opens its own sign-in window. When the share cannot provide a download address, the app may need space to save a copy in `PanDL临时转存（可删除）`. Pausing keeps it for resumption. After completion or removal of the task, the app moves only its verified copy to the recycle bin. If it cannot verify ownership, it leaves the file in place and asks you to check it. It never empties the recycle bin.
- **Telegram** now lists photos and animations alongside videos, audio, voice notes, video messages and files. Choose **+ → 我的 Telegram 对话 → 私聊** (My Telegram chats → Private chats) to select an existing one-to-one conversation. You do not need a share link. The app leaves these chats out of link history and automatic Google Drive uploads. Their downloads remain visible on the device. Secret chats, expiring media and protected posts are unsupported.
- **History** supports **多选** (Select) in video and drive sections, including subfolders. **全选** (Select all) covers all pages of the current search or section. Deleting records leaves downloaded files intact.
- **Android** can remember collapsed sidebar sections and a preferred video quality under **设置 → 下载 → 默认清晰度**. For X sign-in, confirm camera use only on a trusted verification page. The app requests camera access separately for each check.

## Optional AI assistant

On Windows, open **设置 → AI 助手 → 准备并打开** (Settings → AI assistant → Prepare and open). Open the resulting folder in Codex or Claude Code. Review the configuration before enabling `link_downloader`. Try asking it to list qualities for a public video without downloading it.

Only share links and text you are comfortable sending to your AI tool. Use the main app for cloud drives, torrents, Telegram, live streams and playlists. See the [AI assistant guide](AI助手.md) for supported actions and sign-in settings.

## Troubleshooting

| What you see | What to try |
| --- | --- |
| **解析失败** (could not read the link) | Open the item in a browser to check that it is still available. Copy the link to the item itself, then select **重试** (Retry). |
| **去登录** (sign in) | Sign in to the provider inside the app. An existing browser session may be separate. Check whether your account can access the requested quality or file. |
| A video stopped after a restart | Open **下载** and resume the task. On Android check your Wi-Fi and mobile data settings. |
| A Windows error mentions FFmpeg | Check that the portable archive was completely extracted, including `ffmpeg` and its supporting files. Try a fresh copy from the release page and keep the exact error text if it happens again. |

For more help, see the [Chinese FAQ](新手帮助.md#常见问题) or [open an issue](https://github.com/MoyerZhang-Claude/link-downloader/issues). Include the OS, app version from **设置 → 关于** (Settings → About), reproduction steps, expected result and exact error. Use a public example if possible. Remove account details, cookies, private links, QR codes and extraction codes from screenshots and logs.

## Project

The Windows interface uses Python and PySide6. Android uses Kotlin, Compose and a shared Python core. A Go engine handles cloud shares, torrents and Telegram on both platforms. See the [developer guide](Development.md) to run the source or contribute a test.

[GPL-3.0 license](../LICENSE) · [Credits](../README.md#图标与致谢) · [Rights holder contact](../README.md#权利人联系)

package com.videodl.app

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color as AColor
import android.net.Uri
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch

const val GITHUB_URL = "https://github.com/yugao6263-spec/link-downloader"

class MainActivity : ComponentActivity() {
    private val vm: MainViewModel by viewModels()

    private val askNotify = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (!granted) vm.toast("没有通知权限：下载照常进行，但通知栏看不到进度")
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        AppInit.ensure(this)
        if (!vm.shareTaken) {                       // 转屏时界面会重建，不再解析一遍
            vm.shareTaken = true
            // 软件在后台被系统关掉过、重新打开：还是上次那个 intent。点通知安装新版本的不再来一遍，不然一打开就弹安装界面
            if (savedInstanceState == null || intent?.action != AppUpdate.ACTION_INSTALL) handleShare(intent)
        }
        // 安卓 13+ 需要用户允许，才能在通知栏显示下载进度
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            askNotify.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        setContent { App(vm, this) }
    }

    override fun onResume() {
        super.onResume()
        vm.refreshBattery()       // 从系统设置回来后更新「后台不限速」状态
        vm.refreshGreeting()
        vm.refreshBiliIfOffline()
        vm.pan.keepRunning()
        if (AppUpdate.onResume(this)) vm.showAppUpdate = true       // 点了通知，或者刚去手机设置里开了「允许安装应用」：接着装新版本
    }

    override fun onPause() {
        super.onPause()
        AppUpdate.onPause()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleShare(intent)
    }

    /** 在抖音 / B站、网盘等 App 里「分享 → 链接解析下载器」：直接开始解析。
     *  点网页里的磁力链接、在文件管理里点种子文件（选本应用打开）：交给 BT 下载。 */
    private fun handleShare(intent: Intent?) {
        if (intent?.action == AppUpdate.ACTION_INSTALL) {           // 点了通知「新版本已经下好」。从最近任务里重新打开的不算
            if (intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY != 0) return
            AppUpdate.tapNotice()           // 马上就到 onResume：打开更新窗口，下好了的接着装
            return
        }
        if (intent?.action == Intent.ACTION_VIEW) {
            val data = intent.data ?: return
            when {
                data.scheme?.lowercase() in setOf("magnet", "thunder") -> vm.submit(data.toString())
                data.scheme == "file" && data.lastPathSegment?.endsWith(".torrent", ignoreCase = true) == true ->
                    vm.openTorrentFile(data)
                else -> vm.handleSharedFile(data, intent.type)
            }
            return
        }
        if (intent?.action == Intent.ACTION_SEND) {
            val stream = androidx.core.content.IntentCompat.getParcelableExtra(intent, Intent.EXTRA_STREAM, Uri::class.java)
            val text = intent.getStringExtra(Intent.EXTRA_TEXT)
            val isImage = intent.type?.startsWith("image/") == true
            when {
                // 相册里「分享 → 识别二维码」（清单里的 QrShare 别名）：识别图片里的网盘分享二维码
                stream != null && isImage && intent.component?.className?.endsWith(".QrShare") == true -> vm.scanQrImage(stream)
                // 其它直接发给本应用的图片：打开头像编辑
                stream != null && isImage -> vm.openAvatarImage(stream)
                stream != null -> vm.handleSharedFile(stream, intent.type)      // 分享的是文件：登录文件先确认，否则提取里面的链接
                text != null -> vm.submit(text)
            }
        }
    }
}

fun openUri(ctx: Context, uri: Uri, mime: String, vm: MainViewModel) {
    runCatching {
        ctx.startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))
    }.onFailure { vm.toast("没有能打开这个文件的应用") }
}

fun openWeb(ctx: Context, url: String) {
    runCatching { ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) }
}

/** 手机自带的浏览器：vivo、OPPO（一加、realme）、小米、华为、荣耀、三星 */
private val BUILTIN_BROWSERS = listOf("com.vivo.browser", "com.heytap.browser", "com.coloros.browser", "com.nearme.browser",
    "com.android.browser", "com.mi.globalbrowser", "com.huawei.browser", "com.hihonor.browser", "com.sec.android.app.sbrowser")

/** 打开安装包的下载地址。有 vivo、OPPO 用户反馈：同一个链接，用 Edge 下的安装包装不上，用手机自带的浏览器下的就能装
 *  （2026-12；一加 ColorOS 17 上用 Edge 下的 2.8.0 能装，所以只是个别手机）。默认浏览器是 Edge 时先试手机自带的，没有才用 Edge */
fun openDownload(ctx: Context, url: String) {
    val view = Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    val now = runCatching {
        ctx.packageManager.resolveActivity(Intent(Intent.ACTION_VIEW, Uri.fromParts("https", "", null)).addCategory(Intent.CATEGORY_BROWSABLE),
            android.content.pm.PackageManager.MATCH_DEFAULT_ONLY)?.activityInfo?.packageName
    }.getOrNull().orEmpty()
    if (now.startsWith("com.microsoft.emmx"))
        for (p in BUILTIN_BROWSERS) if (runCatching { ctx.startActivity(Intent(view).setPackage(p)) }.isSuccess) return
    openWeb(ctx, url)
}

/** 一定用浏览器打开：直接打开网址的话，装了对应 App 的手机会被那个 App 接走（PikPak 的授权页要在浏览器里开） */
fun openBrowser(ctx: Context, url: String): Boolean {
    val view = Intent(Intent.ACTION_VIEW, Uri.parse(url)).addCategory(Intent.CATEGORY_BROWSABLE).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    view.selector = Intent(Intent.ACTION_VIEW, Uri.fromParts("http", "", null)).addCategory(Intent.CATEGORY_BROWSABLE)
    if (runCatching { ctx.startActivity(view) }.isSuccess) return true
    view.selector = null
    return runCatching { ctx.startActivity(view) }.isSuccess
}

// ================================================================ 整体框架

@Composable
fun App(vm: MainViewModel, activity: ComponentActivity) {
    val dark = isDarkMode(vm.themeMode)
    LaunchedEffect(dark) {
        val style = if (dark) SystemBarStyle.dark(AColor.TRANSPARENT)
                    else SystemBarStyle.light(AColor.TRANSPARENT, AColor.TRANSPARENT)
        activity.enableEdgeToEdge(statusBarStyle = style, navigationBarStyle = style)
    }
    VdTheme(vm.themeMode, vm.darkOled, vm.fontScale / 100f) { CompositionLocalProvider(LocalShowTips provides vm.showTips) {
        var page by rememberSaveable { mutableStateOf("home") }
        val drawer = rememberDrawerState(DrawerValue.Closed)
        LaunchedEffect(page) { if (page != "history") vm.historyModel.picker.cancel() }
        LaunchedEffect(vm.homeRequest) {
            if (vm.homeRequest) { page = "home"; drawer.snapTo(DrawerValue.Closed); vm.homeRequest = false }
        }
        val scope = rememberCoroutineScope()
        val focus = remember { FocusRequester() }
        fun go(p: String) {
            page = p
            scope.launch { drawer.close() }
            if (p == "history") vm.loadHistory()
        }
        val goHome = { go("home") }
        val openSection = { id: Long -> vm.showSection(id); go("history") }
        // 选头像图片：系统照片选择器，不需要存储权限
        val pickAvatar = rememberLauncherForActivityResult(ActivityResultContracts.PickVisualMedia()) { uri ->
            if (uri != null) vm.openAvatarImage(uri)
        }
        val chooseAvatar = { pickAvatar.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly)) }
        BackHandler(enabled = drawer.isOpen) { scope.launch { drawer.close() } }
        BackHandler(enabled = page != "home" && !drawer.isOpen) { page = "home" }
        // 评论还在抓：退到后台接着抓。安卓 11 及以前按返回会关掉界面，抓到的就没了
        BackHandler(enabled = page == "home" && !drawer.isOpen && vm.commentJob?.running == true) { activity.moveTaskToBack(true) }

        ModalNavigationDrawer(
            drawerState = drawer,
            gesturesEnabled = page == "home" || drawer.isOpen,
            scrimColor = Color.Transparent,         // 侧边栏占满整个屏幕，不需要遮罩
            drawerContent = {
                ScaledText(vm.sideFontScale / 100f) { Drawer(vm, page, onNavigate = ::go, onNew = {
                    vm.newSession()          // 像 Claude 的「新建」：回到首页
                    go("home")
                    runCatching { focus.requestFocus() }
                }, onSection = openSection, goHome = goHome) }
            },
        ) {
            Box(Modifier.fillMaxSize().background(P.bg)) {
                when (page) {
                    "tasks" -> TasksScreen(vm) { page = "home" }
                    "history" -> HistoryScreen(vm, { page = "home" }, goHome)
                    "search" -> SearchScreen(vm, { page = "home" }, openSection, goHome)
                    "settings" -> SettingsScreen(vm, chooseAvatar) { page = "home" }
                    "help" -> HelpScreen(vm) { page = "home" }
                    else -> HomeScreen(vm, focus, openDrawer = { scope.launch { drawer.open() } }, goTasks = { go("tasks") })
                }
                Box(Modifier.navigationBarsPadding().imePadding()) {
                    ToastHost(vm.message, vm.toastSeq, bottom = if (page == "home") 130.dp else 32.dp, onDone = vm::toastShown)
                }
            }
        }
        vm.avatarEdit?.let { AvatarEditorScreen(it, onCancel = { vm.avatarEdit = null }, onPickOther = chooseAvatar,
            onSave = vm::saveAvatar) }
        vm.episodeSheet?.let { EpisodeDialog(it, vm) }
        vm.commentJob?.takeIf { it.shown }?.let { CommentScreen(it, vm) }
        vm.duplicate?.let { (item, hit) -> DuplicateDialog(item, hit, vm) }
        vm.coverItem?.let { CoverDialog(it, vm) }
        vm.clipItem?.let { ClipDialog(it, vm) }
        if (vm.askBattery) BatteryDialog(vm)
        if (vm.showAppUpdate) AppUpdateDialog(vm)
        if (vm.showCookieHelp) CookieHelpDialog(vm)
        if (vm.showCookieManager) CookieManagerDialog(vm)
        if (vm.showTour) TourDialog(vm)
        vm.loginModel.pending?.let { ConfirmSharedLogin(vm.loginModel, it) }
        if (vm.helpTitle.isNotEmpty()) HelpEntryDialog(vm.helpTitle, vm) { page = "help" }
        vm.galleryItem?.let { GalleryPicker(it, vm) }
        if (vm.showQrScanner) QrScanner(vm)
        vm.diagText?.let { VdAlert("弹幕版详情", it, "知道了", onConfirm = { vm.diagText = null }, onDismiss = { vm.diagText = null }) }
        vm.renaming?.let { RenameDialog(it, vm) }
        vm.detailsOf?.let { DetailsSheet(it, vm) }
        vm.detailsItem?.let { DetailsSheet(it, vm) }
        vm.moving?.let { MoveDialog(it, vm) }
        vm.renamingParse?.let { ParseRenameDialog(it, vm) }
        vm.movingParse?.let { ParseMoveDialog(it, vm) }
        vm.sectionEditor?.let { SectionDialog(it, vm) }
        vm.pan.login?.let { PanLoginDialog(it, vm) }
        vm.tg.login?.let { TgLoginDialog(it, vm) }
        vm.tg.picker?.let { TgPickerDialog(it, vm) }
        vm.pan.captcha?.let { PanCaptchaDialog(it, vm) }
        if (NetGuard.asking) MeteredDialog()
    } }
}

/** 流量保护：换到移动数据（或在移动数据下新加下载）时，下载先暂停，问要不要用流量继续 */
@Composable
private fun MeteredDialog() {
    val left = NetGuard.remaining()
    VdAlert("正在用移动数据",
        "为了不用掉你的流量，下载已经暂停" + (if (left > 0) "（还剩约 ${fmtSize(left)}）" else "") + "。连上 Wi-Fi 后会自动继续。\n\n" +
            "可以在 设置 → 后台与网站登录 →「用移动数据时」里改成照常下载或只用 Wi-Fi。",
        "继续用流量下载", dismiss = "等连上 Wi-Fi",
        onConfirm = { NetGuard.continueOnMetered() }, onDismiss = { NetGuard.waitForWifi() })
}

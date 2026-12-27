// 在迅雷官网读取分享、按需转存。登录、验证码和权限判断始终由官网处理。
// 两端只接收约定的结果，不取网页的 Cookie、登录令牌或验证票据。
async function readXunlei(request) {
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
    if (location.origin !== "https://pan.xunlei.com") return {error: "origin"};
    const {op, shareId, pass, folder, page, fileId, owner, name, bytes, digest, dir, backup, infoHash, taskId, path} = request;
    const magnet = ["magnetList", "magnetSave", "magnetFile"].includes(op);
    if (magnet && location.pathname !== "/") return {error:"origin"};
    const sharePage = ["list", "link", "stage"].includes(op);
    if (sharePage && location.pathname.replace(/\/$/, "") !== "/s/" + shareId)
        return {error: "origin"};
    if (magnet && (typeof infoHash !== "string" || !/^[0-9a-f]{40}$/.test(infoHash))) return {error:"operation"};
    if (!sharePage && !magnet && !["account", "saved", "trash"].includes(op)) return {error: "operation"};
    let store;
    for (let n = 0; n < 100; n++) {
        store = window.$nuxt?.$store;
        if (store?.state.users && !store.state.users.isCheckingLogin &&
            (!sharePage || store.state.share?.shareInfo?.shareStatusName)) break;
        await wait(150);
    }
    if (!store?.state.users || store.state.users.isCheckingLogin) return {error: "timeout"};
    const user = () => store.getters["users/isLogin"] ? String(store.getters["users/userId"] || "") : "";
    const uid = user();
    if (op === "account") return {uid};
    if (owner && uid !== owner) return {error: "login"};
    const signedIn = () => !!owner && owner !== "0" && user() === owner;
    if (op !== "list" && !signedIn()) return {error: "login"};
    const validID = id => typeof id === "string" && id !== "0" && /^[A-Za-z0-9_+=-]{1,256}$/.test(id);
    if (["stage", "saved", "trash"].includes(op) &&
        (!validID(fileId) || !/^[A-Za-z0-9_-]{6,128}$/.test(shareId || "") ||
         !/^[a-f0-9]{40}$/i.test(digest || "") || !/^\d{1,19}$/.test(bytes || "") ||
         !name || typeof name !== "string" || name.length > 1024 || /[\x00-\x1f\x7f]/.test(name)))
        return {error: "operation"};
    const project = f => ({
        id: f.id, name: f.name, kind: f.kind, size: String(f.size ?? ""),
        modified: f.user_modified_time || f.modified_time || ""
    });
    const matches = f => f?.kind === "drive#file" && !f.trashed && f.name === name && String(f.size) === bytes;
    const sameHash = f => !!digest && f?.hash?.toLowerCase() === digest.toLowerCase();
    const tempName = "PanDL临时转存（可删除）";
    // 只检查根目录中的临时文件夹、该目录内的候选项。目录不完整时不能推断文件不存在。
    async function children(parent, foldersOnly = false) {
        const filters = {trashed: {eq: false}};
        if (foldersOnly) filters.kind = {eq: "drive#folder"};
        const files = [], seen = new Set();
        let next = "";
        do {
            if (seen.has(next) || seen.size > 100 || !signedIn()) throw new Error();
            const token = next;
            seen.add(token);
            next = "";
            const page = await store.dispatch("drive/getFolders", {
                parent_id: parent, limit: 200, filters, page_token: token, onNextPageToken: t => next = t || ""
            });
            if (!Array.isArray(page) || (!page.length && next)) throw new Error();
            for (const f of page) {
                const item = store.state.drive.all[f.id];
                if (!item || item.id !== f.id) throw new Error();
                files.push(item);
            }
        } while (next);
        return files;
    }

    const rootDir = d => d?.kind === "drive#folder" && d.name === tempName && !d.trashed &&
        validID(d.id) && (!d.parent_id || d.parent_id === "0") && String(d.user_id) === owner && !d.space;
    async function tempFolder(create) {
        const dirs = (await children("", true)).filter(f => f.name === tempName);
        if (dirs.length === 1 && rootDir(dirs[0])) return dirs[0].id;
        if (!create || dirs.length || !signedIn()) return "";
        const made = await store.dispatch("drive/addNewFolder", {parentId:"", name:tempName, space:""});
        return rootDir(made?.file) ? made.file.id : "";
    }

    async function ownFile(id) {
        const batch = await store.dispatch("drive/batchGetFileInfo", {ids:[id]});
        if (!Array.isArray(batch?.files)) throw new Error();
        const entry = batch.files.find(f => f.id === id);
        if (!entry || entry.trashed || entry.space || String(entry.user_id) !== owner) return null;
        await store.dispatch("drive/getFileInfo", id);
        const file = store.state.drive.all[id];
        if (!file || file.id !== id || file.trashed || file.space || file.user_id !== owner || !signedIn())
            return null;
        return {entry, file};
    }

    async function checkCopy(parent, id) {
        if (!validID(id) || !validID(parent) || id === parent || fileId === id || fileId === parent) return null;
        const copy = await ownFile(id);
        if (!copy || copy.entry.params?.share_id !== shareId || !matches(copy.entry) ||
            !matches(copy.file) || !sameHash(copy.file) || copy.entry.parent_id !== parent || copy.file.parent_id !== parent)
            return null;
        return copy.file;
    }

    async function useCopy() {
        if (!validID(dir) || !validID(backup) || dir === backup || backup === fileId || dir === fileId)
            return {error:"retained"};
        if (await tempFolder(false) !== dir) return {error:"retained"};
        const entries = await children(dir);
        if (!entries.some(f => f.id === backup)) {
            // 文件也可能已被用户移走，不能只凭原目录中不可见就当作清理成功。
            const current = await store.dispatch("drive/batchGetFileInfo", {ids:[backup]});
            if (!signedIn() || !Array.isArray(current?.files)) return {error:"network"};
            return current.files.some(v => v.id === backup && !v.trashed)
                ? {error:"retained"} : {error:"missing"};
        }
        const file = await checkCopy(dir, backup);
        if (!file || !signedIn()) return {error:"retained"};
        if (op === "saved") {
            return file.web_content_link ? {status:"OK", url:file.web_content_link} : {error:"noLink"};
        }
        // 只把核对过的一份副本移入回收站。不删目录，不按文件名删除，不清空回收站。
        await store.dispatch("drive/trashFile", backup);
        const after = await store.dispatch("drive/batchGetFileInfo", {ids:[backup]});
        if (!signedIn() || !Array.isArray(after?.files) || after.files.some(v => v.id === backup && !v.trashed))
            return {error:"network"};
        return {status:"OK"};
    }

    // 磁力链接只传 BTIH。用官网的解析、云添加和传输列表，不把 Tracker、站点密钥交给云盘。
    const magnetURL = "magnet:?xt=urn:btih:" + infoHash;
    const magnetDir = "PanDL磁力下载";
    const validPart = s => typeof s === "string" && s.length <= 1024 && !!s.trim() &&
        s !== "." && s !== ".." && !/[\\/\x00-\x1f\x7f]/.test(s);
    const validHash = s => typeof s === "string" && /^[a-f0-9]{40}$/i.test(s);
    const owned = f => validID(f?.id) && String(f.user_id) === owner && !f.trashed && !f.space;
    async function previewMagnet() {
        const data = await store.dispatch("drive/getFilesFromUrls", {urls:magnetURL, with:["file_category"]});
        const top = data?.list?.resources;
        if (!signedIn()) return {error:"login"};
        if (data?.list?.next_page_token || !Array.isArray(top) || top.length !== 1 ||
            top[0]?.meta?.bt_infohash?.toLowerCase() !== infoHash) return {error:"magnet"};
        const files = [];
        let total = 0;
        function walk(item, parent, depth) {
            if (!validPart(item?.name) || depth > 64 || files.length >= 10000) return false;
            const full = parent ? parent + "/" + item.name : item.name;
            if (full.length > 4096) return false;
            if (item.is_dir) {
                const sub = item.dir?.resources;
                return !item.dir?.next_page_token && Array.isArray(sub) && sub.length &&
                    sub.every(child => walk(child, full, depth+1));
            }
            const size = String(item.file_size ?? "");
            if (!/^\d{1,19}$/.test(size) || !Number.isSafeInteger(Number(size))) return false;
            files.push({path:full, size, digest:validHash(item.meta?.hash) ? item.meta.hash : ""});
            total += Number(size);
            return true;
        }
        const root = top[0];
        if (!walk(root, "", 1) || !files.length || !Number.isSafeInteger(total) ||
            Number(root.file_count) !== files.length || Number(root.file_size) !== total) return {error:"magnet"};
        return {status:"OK", title:root.name, files};
    }

    // 云下载是用户主动保留的文件。只在专用目录操作，绝不使用临时转存和回收接口。
    async function magnetFolder(create) {
        const dirs = (await children("", true)).filter(f => f.name === magnetDir);
        if (!dirs.length && !create) return null;
        let folder = dirs[0];
        if (!dirs.length && create && signedIn()) {
            const made = await store.dispatch("drive/addNewFolder", {parentId:"", name:magnetDir, space:""});
            folder = made?.file;
        }
        return dirs.length <= 1 && owned(folder) && folder.kind === "drive#folder" && folder.name === magnetDir &&
            (!folder.parent_id || folder.parent_id === "0") && signedIn() ? folder.id : "";
    }

    const sameTask = t => owned(t) && t.type === "offline" && t.params?.url?.toLowerCase() === magnetURL;
    const running = t => t.phase === "PHASE_TYPE_PENDING" || t.phase === "PHASE_TYPE_RUNNING";

    // 官网 getTasks 返回本页未完成的任务，把所有分页累加到 drive.tasks.list。
    // 中途刷新、游标卡住、任务缺失时都不能把不完整的列表当成“从没交过”。
    async function existingMagnet(parent, entries) {
        const incomplete = {error:"magnetHistory"};
        const conflict = {error:"magnetConflict"};
        const drive = store.state.drive, tokens = new Set(), ids = [];
        if (entries.length > 1) return conflict;
        for (let i=0; i<100; i++) {
            const before = drive.tasks;
            const active = await store.dispatch("drive/getTasks", {refresh:i===0, limit:100, phaseCheck:false});
            const page = drive.tasks;
            if (!signedIn()) return {error:"login"};
            if (!Array.isArray(active) || !Array.isArray(page?.list) || before === page ||
                typeof page.pageToken !== "string" || page.list.length < ids.length ||
                page.pageToken && page.list.length === ids.length) return incomplete;
            const tasks = page.list.map(x => typeof x === "string" ? drive.all[x] : x);
            if (ids.some((id,j) => id !== tasks[j]?.id)) return incomplete;
            for (const t of tasks.slice(ids.length)) {
                if (!validID(t?.id) || !t.phase || !t.type) return incomplete;
                ids.push(t.id);
                if (t.type === "offline" && running(t) && (!t.params?.url || !owned(t))) return incomplete;
                if (!sameTask(t)) continue;
                const root = entries[0];
                if (owned(root) && root.id === t.file_id && root.parent_id === parent) {
                    if (t.phase === "PHASE_TYPE_COMPLETE") return {status:"OK", taskId:t.id};
                    if (running(t)) return {status:"PENDING", taskId:t.id};
                }
                if (running(t)) return conflict;
            }
            if (!page.pageToken) return entries.length ? conflict : null;
            if (tokens.has(page.pageToken)) return incomplete;
            tokens.add(page.pageToken);
        }
        return incomplete;
    }
    function urlDialog(v) {
        const tag = v?.$options?._componentTag;
        if (tag === "FileUrlDialog") return {desktop:v};
        if (tag === "HomeTransferActions" && typeof v.openAdd === "function") return {mobile:v};
        for (const child of v?.$children || []) {
            const box = urlDialog(child);
            if (box) return box;
        }
    }
    // 移动版只有点开云添加才会加载表单。它从当前目录读取保存位置，完成事件也不同。
    async function submitMobile(actions, parent) {
        if (actions.$store !== store || actions.selecting || actions.addLoading ||
            !await actions.openAdd() || !signedIn()) return {error:"operation"};
        const form = actions.$refs?.urlUploadButton;
        if (!form || form.$store !== store || typeof form.onUpload !== "function" || typeof form.$once !== "function" ||
            form.isInSafebox || form.isLoading || form.uploadUrls || form.unionId) return {error:"operation"};
        const result = await store.dispatch("drive/getFiles", {parent_id:parent, page_token:"", limit:20});
        if (result !== "success" || store.state.drive.parentId !== parent || !signedIn()) return {error:"operation"};
        form.uploadUrls = magnetURL;
        if (form.uploadUrls !== magnetURL || actions.$refs.urlUploadButton !== form ||
            form.isInSafebox || form.isLoading || form.unionId || !signedIn()) return {error:"operation"};
        let done = false, job;
        form.$once("upload", (results, ok) => {
            if (ok && results?.length === 1 && results[0]?.upload_type === "UPLOAD_TYPE_URL") job = results[0].task;
            done = true;
        });
        submitted = true;
        await form.onUpload();
        for (let n=0; !done && n<100 && signedIn(); ++n) await wait(200);
        return {job};
    }
    async function submitDesktop(dialog, parent) {
        let job;
        dialog.$once("ok", (links, results) => {
            if (links?.length === 1 && links[0] === magnetURL && results?.length === 1 &&
                results[0]?.upload_type === "UPLOAD_TYPE_URL") job = results[0].task;
        });
        dialog.parentId = parent;
        dialog.val = magnetURL;
        if (!signedIn() || dialog.parentId !== parent || dialog.val !== magnetURL) return {error:"operation"};
        submitted = true;
        await dialog.handleOk();
        return {job};
    }
    async function addMagnet() {
        if (!validPart(name)) return {error:"operation"};
        // 先查再写。回执丢失、切换设备或网页表单暂时不可用时也能复用已核对的同一份任务。
        let parent = await magnetFolder(false);
        if (parent === "") return {error:"magnetConflict"};
        const entries = parent ? (await children(parent)).filter(f => f.name === name) : [];
        const existing = await existingMagnet(parent, entries);
        if (existing) return existing;
        // 调用官网自身的「新建离线链接任务」，由网页检查账号、权限和额度。登录页不接收数据。
        let entry;
        for (let i=0; i<60 && !entry; i++) {
            entry = urlDialog(window.$nuxt);
            if (!entry) await wait(100);
        }
        const dialog = entry?.desktop;
        if (!entry || !signedIn() || dialog && (dialog.filetype === "link" || dialog.isInSafebox ||
            typeof dialog.handleOk !== "function" || typeof dialog.$once !== "function")) return {error:"operation"};
        if (!parent) parent = await magnetFolder(true);
        if (!parent || (await children(parent)).some(f => f.name === name)) return {error:"magnetConflict"};
        const {job,error} = dialog ? await submitDesktop(dialog, parent) : await submitMobile(entry.mobile, parent);
        if (error) return {error};
        if (!signedIn() || !owned(job) || job.type !== "offline") return {error:"magnetPending"};
        // 官网最初回执中可能没有 file_id、url。只对照本次任务编号查询，等网址和账号均可核实。
        for (let n=0; n<6; n++) {
            if (n) await wait(700);
            if (!signedIn()) break;
            const t = await store.dispatch("drive/getTaskInfo", job.id);
            if (t?.id !== job.id || !owned(t) || !signedIn()) break;
            if (t.phase === "PHASE_TYPE_ERROR") return {error:"magnetFailed"};
            if (sameTask(t)) {
                if (running(t)) return {status:"PENDING",taskId:t.id};
                if (t.phase === "PHASE_TYPE_COMPLETE") return {status:"OK",taskId:t.id};
            }
        }
        return {error:"magnetPending"};
    }

    async function readMagnetFile() {
        const parts = typeof path === "string" ? path.split("/") : [];
        if (!validID(taskId) || !parts.length || parts.length > 64 || !parts.every(validPart) ||
            !/^\d{1,19}$/.test(bytes) || (digest && !validHash(digest))) return {error:"operation"};
        const task = await store.dispatch("drive/getTaskInfo", taskId);
        if (!signedIn() || task?.id !== taskId || !sameTask(task)) return {error:"changed"};
        if (running(task)) return {status:"PENDING"};
        if (task.phase !== "PHASE_TYPE_COMPLETE" || !validID(task.file_id)) return {error:"magnetFailed"};
        let parent = await magnetFolder(false);
        if (!parent) return {error:"changed"};
        for (let i=0; i<parts.length; ++i) {
            const found = (await children(parent)).filter(f => f.name === parts[i]);
            const f = found[0];
            if (found.length !== 1 || !owned(f) || f.parent_id !== parent ||
                (!i && f.id !== task.file_id) || !signedIn()) return {error:"changed"};
            if (i !== parts.length-1) {
                if (f.kind !== "drive#folder" || f.id === parent) return {error:"changed"};
                parent = f.id;
                continue;
            }
            if (f.kind !== "drive#file" || String(f.size) !== bytes) return {error:"changed"};
            const own = await ownFile(f.id);
            const file = own?.file;
            if (!own || ![own.entry,file].every(v => v.parent_id === parent && v.name === f.name &&
                v.kind === "drive#file" && String(v.size) === bytes) ||
                file.params?.task_id !== taskId || !validHash(file.hash) || (digest && !sameHash(file)) ||
                !signedIn()) return {error:"changed"};
            if (!file.web_content_link) return {error:"noLink"};
            return {status:"OK",url:file.web_content_link,digest:file.hash};
        }
        return {error:"changed"};
    }

    let submitted = false;
    async function stageCopy(file, root) {
        if (file.id !== fileId || !matches(file) || !sameHash(file)) return {error:"changed"};
        const parent = await tempFolder(true);
        if (!parent || parent === fileId) return {error:"conflict"};
        const before = await children(parent);
        // 同名文件可能是另一项仍在进行的下载，它随时可能被原任务清理。续传只凭自己的回执。
        if (before.some(f => f.name === name)) return {error:"conflict"};
        if (!signedIn()) return {error:"login"};
        submitted = true;
        const result = await store.dispatch("share/postRestore", {
            parent_id:parent, specify_parent_id:true, share_id:shareId, pass_code_token:root.pass_code_token,
            ancestor_ids:[], file_ids:[fileId]
        });
        if (result?.share_status !== "OK" || !["RESTORE_START", "RESTORE_COMPLETE"].includes(result.restore_status))
            return {error:"restore"};
        // 官网有时把目录编号放在 file_id，将原件和副本的映射放在 trace_file_ids。
        // 只接受本次单文件转存的确切对应关系，不用名字、时间或编号子串认领。
        function returnedCopy(id) {
            if (result.file_id === id) return true;
            if (result.file_id !== parent || !validID(result.restore_task_id) ||
                String(result.params?.total_count) !== "1") return false;
            let trace = result.params.trace_file_ids;
            if (typeof trace === "string") {
                try { trace = JSON.parse(trace); } catch { return false; }
            }
            if (!trace || typeof trace !== "object" || Array.isArray(trace)) return false;
            const pairs = Object.entries(trace);
            if (pairs.length !== 1) return false;
            const [[left, right]] = pairs;
            return left === fileId && right === id;
        }
        const ids = new Set(before.map(f => f.id));
        for (let step=0; step<12; step++) {
            if (step) await wait(1000);
            const found = (await children(parent)).filter(f => f.name === name && !ids.has(f.id));
            if (!found.length) continue;
            if (found.length !== 1 || !await checkCopy(parent, found[0].id)) return {error:"retained"};
            return {status:"OK", dir:parent, backup:found[0].id, owned:returnedCopy(found[0].id)};
        }
        return {error:"restore"};
    }

    try {
        if (op === "magnetList") return await previewMagnet();
        if (op === "magnetSave") return await addMagnet();
        if (op === "magnetFile") return await readMagnetFile();
        if (op === "saved" || op === "trash") return await useCopy();
        const common = {share_id: shareId, limit: 100, scene: "NORMAL"};
        const root = await store.dispatch("share/getShare", {params: {
            ...common, pass_code: pass || "", page_token: folder ? "" : page || ""
        }});
        if (root?.share_status !== "OK") return {status: root?.share_status || "UNKNOWN"};
        const params = {...common, pass_code_token: root.pass_code_token,
                        parent_id: folder || "", page_token: page || ""};
        if (op === "list") {
            const result = folder ? await store.dispatch("share/getDetail", {params}) : root;
            if (result?.share_status !== "OK" || !Array.isArray(result.files))
                return {status: result?.share_status || "UNKNOWN"};
            return {status: "OK", title: root.title, next: result.next_page_token || "",
                    files: result.files.map(project)};
        }
        if (!owner || user() !== owner) return {error: "login"};
        const f = await store.dispatch("share/getShareFileInfo", {
            share_id: shareId, file_id: fileId, folder_id: folder || "", pass_code_token: root.pass_code_token
        });
        if (user() !== owner) return {error: "login"};
        if (!f?.id || f.id !== fileId) return {error: "file"};
        if (op === "stage") return await stageCopy(f, root);
        let url = f.web_content_link || "";
        if (!url && String(f.user_id) === owner) {
            const own = await ownFile(fileId);
            if (own && own.file.name === f.name && String(own.file.size) === String(f.size) &&
                f.hash && own.file.hash === f.hash) url = own.file.web_content_link || "";
        }
        return {status: "OK", file: project(f), digest: f.hash || "", url};
    } catch (e) {
        const kind = e?.error || e?.response?.data?.error;
        if (op === "magnetSave" && submitted) {
            if (kind === "task_create_count_limit") return {error:"quota"};
            if (kind === "file_space_not_enough") return {error:"space"};
            return {error:"magnetPending"};
        }
        if (submitted && !(typeof kind === "string" && /space_not_enough|quota_exceeded|space_insufficient/.test(kind)))
            return {error: "restore"};
        if (kind === "unauthenticated" || kind === "invalid_token") return {error: "login"};
        if (typeof kind === "string" && kind.includes("captcha")) return {error: "verify"};
        if (typeof kind === "string" && /space_not_enough|quota_exceeded|space_insufficient/.test(kind))
            return {error: "space"};
        if (op === "stage") return {error: "restore"};
        return {error: "network"};
    }
}

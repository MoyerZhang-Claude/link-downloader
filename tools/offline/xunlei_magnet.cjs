// 迅雷网页替身。只读预览、显式提交和按回执取文件互相独立。
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const script = fs.readFileSync(path.resolve(__dirname, '../../app/xunlei_web.js'), 'utf8');

function site() {
    const owner = '88', infoHash = 'ba'.repeat(20), digest = 'cd'.repeat(20);
    const url = 'magnet:?xt=urn:btih:' + infoHash;
    const dir = {kind:'drive#folder',name:'PanDL磁力下载',id:'cache',user_id:owner};
    const root = {kind:'drive#folder',name:'example',id:'root',user_id:owner,parent_id:dir.id};
    const file = {kind:'drive#file',name:'sample.bin',id:'leaf',user_id:owner,parent_id:root.id,size:'31',
        hash:digest,params:{task_id:'job'},web_content_link:'https://dl.xunlei.com/sample'};
    const task = {type:'offline',id:'job',file_id:root.id,user_id:owner,phase:'PHASE_TYPE_COMPLETE',params:{url}};
    const meta = {name:root.name,file_count:1,file_size:'31',meta:{bt_infohash:infoHash,status:'1'},is_dir:true,
        dir:{resources:[{name:file.name,file_size:'31',file_index:0,meta:{hash:digest,status:'1'}}]}};
    const tree = {'':[dir],cache:[],root:[file]};
    const queue = {list:[]}, writes = [];
    const all = {cache:dir,root,leaf:file,job:task};
    const st = {
        getters:{'users/isLogin':true,'users/userId':owner},
        state:{users:{},drive:{all,tasks:queue}},
        async dispatch(op,arg) {
            switch(op) {
                case 'drive/getFilesFromUrls':
                    assert.equal(arg.urls,url);
                    return {list:{resources:[meta]}};
                case 'drive/getFolders': return tree[arg.parent_id];
                case 'drive/getFiles':
                    assert.equal(arg.parent_id,dir.id);
                    this.state.drive.parentId=arg.parent_id;
                    return 'success';
                case 'drive/getTasks':
                    this.state.drive.tasks = {list:queue.list.slice(),pageToken:''};
                    return [];
                case 'drive/getTaskInfo': assert.equal(arg,task.id); return task;
                case 'drive/batchGetFileInfo': return {files:arg.ids.map(id=>all[id])};
                case 'drive/getFileInfo': assert.equal(arg,file.id); return;
                case 'drive/addNewFolder': writes.push('folder'); tree[''].push(dir); return {file:dir};
                default: throw Error('unexpected');
            }
        }
    };
    const box = {
        $options:{_componentTag:'FileUrlDialog'},
        $once(type,fn){ assert.equal(type,'ok'); this.ok=fn; },
        async handleOk(){
            assert.equal(this.val,url);
            assert.equal(this.parentId,dir.id);
            writes.push('save');
            queue.list.push(task.id);
            tree.cache.push(root);
            this.ok([url],[{task,upload_type:'UPLOAD_TYPE_URL'}]);
        }
    };
    const location = {origin:'https://pan.xunlei.com',pathname:'/'};
    const read = vm.runInNewContext('('+script+')',{
        window:{$nuxt:{$store:st,$children:[box]}},location,setTimeout:fn=>fn()
    });
    const go = (op,opts={}) => read({op,owner,infoHash,...opts});
    const save = () => go('magnetSave',{name:root.name});
    const get = (extra={}) => go('magnetFile',{taskId:'job',path:'example/sample.bin',bytes:'31',digest,...extra});
    return {go,save,get,location,meta,tree,queue,dir,root,file,task,box,st,writes};
}
function mobile() {
    const s=site();
    const form = s.form = {
        $store:s.st, uploadUrls:'', unionId:'',
        $once(event,fn){assert.equal(event,'upload');this.finish=fn;},
        async onUpload(){
            assert.equal(s.st.state.drive.parentId,s.dir.id);
            assert.equal(this.uploadUrls,s.task.params.url);
            s.writes.push('mobile');
            s.tree.cache.push(s.root);
            s.queue.list.push(s.task.id);
            this.finish([{task:s.task,upload_type:'UPLOAD_TYPE_URL'}],true);
        }
    };
    Object.assign(s.box, {
        $options:{_componentTag:'HomeTransferActions'}, $store:s.st, $refs:{},
        async openAdd(){this.$refs.urlUploadButton=form;return true;}
    });
    return s;
}
async function test() {
    // 单文件种子直接在专用目录下，不多拼一层文件夹。复用已完成的记录时仍核对任务和文件。
    for (const create of [site, mobile]) {
        const a = create();
        Object.assign(a.meta, {is_dir:false, name:a.file.name, dir:undefined});
        a.meta.meta.hash = a.file.hash;
        a.file.parent_id = a.dir.id;
        a.task.file_id = a.file.id;
        a.tree.cache.push(a.file);
        a.queue.list.push(a.task.id);
        const listing = await a.go('magnetList');
        assert.equal(listing.title, a.file.name);
        assert.equal(listing.files[0].path, a.file.name);
        assert.equal((await a.go('magnetSave', {name:listing.title})).taskId, a.task.id);
        assert.equal((await a.get({path:listing.files[0].path})).url, a.file.web_content_link);
        assert.deepEqual(a.writes, []);
        const dispatch = a.st.dispatch.bind(a.st);
        a.st.dispatch = async (op, arg) => {
            const r = await dispatch(op, arg);
            if (op === 'drive/getFileInfo') a.st.getters['users/userId'] = 'another';
            return r;
        };
        assert.ok((await a.get({path:a.file.name})).error);
        assert.deepEqual(a.writes, []);
    }
    // 任务列表分页时，第一屏没找到不代表从没交过。异常、游标停滞、页面刷新都不能新建。
    for (const mode of ['running','completed','missing','stale','repeated','invalid','changed','last']) {
        const a=site();
        const first={...a.task,id:'older',params:{url:'https://example.invalid/other'}};
        const dispatch=a.st.dispatch.bind(a.st);
        const seen=[];
        if (mode==='completed') a.tree.cache.push(a.root);
        a.st.dispatch=async(op,arg)=>{
            if (op!=='drive/getTasks') return dispatch(op,arg);
            seen.push(arg.refresh);
            if (mode==='stale') return [];
            const partial={list:[first],pageToken:'next'};
            if (!arg.refresh) {
                partial.list.push(mode==='missing'?'does-not-exist':mode==='running'?{...a.task,
                    file_id:'',phase:'PHASE_TYPE_RUNNING'}:mode==='completed'?a.task:{...first,id:'other'});
                if (mode==='changed') partial.list[0]={...first,id:'replacement'};
                if (mode!=='repeated') partial.pageToken='';
            }
            a.st.state.drive.tasks=partial;
            return mode==='invalid'?null:[];
        };
        const result=await a.save();
        if (mode==='completed' || mode==='last') {
            assert.equal(result.taskId,'job',mode);
            assert.deepEqual(seen,[true,false]);
        } else assert.ok(result.error,mode);
        assert.deepEqual(a.writes,mode==='last'?['save']:[],mode);
    }
    const phone=mobile();
    assert.equal((await phone.save()).taskId,'job');
    assert.equal((await phone.save()).taskId,'job');
    assert.equal((await phone.get()).status,'OK');
    assert.deepEqual(phone.writes,['mobile']);
    for (const mutate of [
        a=>a.form.isInSafebox=true, a=>a.form.isLoading=true, a=>a.form.uploadUrls='occupied',
        a=>a.box.openAdd=()=>false, a=>a.form.$store={}, a=>a.form.unionId='other',
        a=>{const old=a.st.dispatch.bind(a.st);a.st.dispatch=async(op,arg)=>{
            const ret=await old(op,arg);
            if(op==='drive/getFiles') a.st.state.drive.parentId='other';
            return ret;
        }},
    ]) {
        const a=mobile();mutate(a);
        assert.ok((await a.save()).error,String(mutate));
        assert.deepEqual(a.writes,[]);
    }
    const uncertain=mobile();
    uncertain.form.onUpload=async function(){this.finish([]);};
    assert.equal((await uncertain.save()).error,'magnetPending');
    const s = site();
    s.tree['']=[];
    const data = await s.go('magnetList');
    assert.equal(data.status,'OK');
    assert.equal(data.files[0].path,'example/sample.bin');
    assert.equal(data.files[0].digest,s.file.hash);
    assert.deepEqual(s.writes,[]);
    assert.equal((await s.save()).taskId,'job');
    assert.equal((await s.save()).taskId,'job');
    assert.deepEqual(s.writes,['folder','save']);
    assert.equal((await s.get()).url,s.file.web_content_link);
    for (const mutate of [
        a=>a.file.user_id='other', a=>a.file.hash='ab'.repeat(20),
        a=>a.task.user_id='other', a=>a.task.params.url+='&extra=wrong',
        a=>a.task.file_id='other', a=>a.task.type='something-else', a=>a.root.parent_id='foreign',
        a=>a.file.parent_id='foreign', a=>a.file.size='32', a=>a.file.trashed=true,
        a=>a.tree.root.push(a.file), a=>a.file.params.task_id='wrong',
        a=>a.task.phase='PHASE_TYPE_ERROR', a=>a.st.getters['users/isLogin']=false
    ]) {
        const a=site();
        await a.save();
        mutate(a);
        assert.ok((await a.get()).error, String(mutate));
        assert.deepEqual(a.writes,['save']);
    }
    for (const mutate of [
        a=>a.meta.meta.bt_infohash='ff'.repeat(20),
        a=>a.meta.file_count=2, a=>a.meta.dir.next_page_token='more',
        a=>a.meta.dir.resources[0].name='../bad', a=>a.meta.dir.resources[0].file_size='32',
        a=>a.location.origin+=' .invalid', a=>a.st.getters['users/userId']='other'
    ]) {
        const a=site();mutate(a);
        assert.ok((await a.go('magnetList')).error);
        assert.deepEqual(a.writes,[]);
    }
    for(const mutate of [
        a=>a.dir.user_id='someone', a=>a.dir.space='shared', a=>a.dir.parent_id='elsewhere',
        a=>a.tree.cache.push(a.root),a=>a.box.isInSafebox=true,a=>a.box.filetype='link',
        a=>a.st.getters['users/isLogin']=false,a=>a.location.origin+='@example.invalid'
    ]) {
        const a=site();mutate(a);
        assert.ok((await a.save()).error,String(mutate));
        assert.deepEqual(a.writes,[]);
    }
    s.task.phase='PHASE_TYPE_RUNNING';
    assert.equal((await s.get()).status,'PENDING');
    assert.ok((await s.go('magnetList',{infoHash:'a'.repeat(40)+'&dn=x'})).error);
    const missing=site();
    missing.box.handleOk=async()=>{};
    assert.equal((await missing.save()).error,'magnetPending');
}
test().catch(err=>{console.error(err);process.exitCode=1;});

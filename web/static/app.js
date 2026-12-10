'use strict';

const get = id => document.getElementById(id);
const tabs = [...document.querySelectorAll('[role="tab"]')];
const taskStates = {
  queued: '等待中', running: '下载中', merging: '处理中', paused: '已暂停',
  done: '已完成', completed: '已完成', exists: '已存在', failed: '失败', canceled: '已取消'
};
let noticeTimer;
let refreshSequence = 0;
let appliedSequence = 0;

function element(tag, text, css) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (css) node.className = css;
  return node;
}

function notify(text, error = false) {
  const notice = get('notice');
  notice.textContent = text;
  notice.classList.toggle('error', error);
  notice.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { notice.hidden = true; }, error ? 12000 : 4500);
}

async function request(path, data) {
  const options = data === undefined ? {} : {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Link-Downloader': '1'},
    body: JSON.stringify(data)
  };
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '请求失败');
  return result;
}

function action(label, run, primary = false) {
  const button = element('button', label, primary ? 'primary' : 'secondary');
  button.type = 'button';
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      await run();
    } catch (error) {
      notify(error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

function selectTab(id, focus = false) {
  for (const tab of tabs) {
    const selected = tab.id === 'tab-' + id;
    tab.setAttribute('aria-selected', selected);
    tab.tabIndex = selected ? 0 : -1;
    get(tab.getAttribute('aria-controls')).hidden = !selected;
    if (selected && focus) tab.focus();
  }
}

function bytes(value) {
  if (!(value > 0)) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const unit = Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1);
  return (value / 1024 ** unit).toFixed(unit ? 1 : 0) + ' ' + units[unit];
}

function openHeading(card, title, badge, style = '') {
  const heading = element('div', '', 'item-heading');
  heading.append(element('h2', title));
  if (badge) heading.append(element('span', badge, 'badge ' + style));
  card.append(heading);
}

function renderVideo(video, job, index) {
  const variant = element('div', '', 'variant');
  openHeading(variant, video.title, video.platform);
  const minutes = Math.floor(video.duration / 60);
  const seconds = Math.floor(video.duration % 60);
  const metadata = [video.uploader, video.duration && minutes + ':' + String(seconds).padStart(2, '0')].filter(Boolean);
  if (metadata.length) variant.append(element('p', metadata.join(' · '), 'metadata'));
  if (!video.options.length) {
    variant.append(element('p', video.locked || '没有可下载的格式', 'metadata'));
    return variant;
  }
  const row = element('div', '', 'quality');
  const select = document.createElement('select');
  select.setAttribute('aria-label', video.title + '的下载格式');
  for (const [i, option] of video.options.entries()) {
    const node = element('option', option.label);
    node.value = String(i);
    select.append(node);
  }
  row.append(select, action('下载', async () => {
    const result = await request('/api/download-video', {job: job.id, video: index, quality: Number(select.value)});
    if (result.existing === 'paused') notify('任务已暂停，可在下载列表中继续');
    else notify(result.existing ? '任务已在下载列表中' : '已加入下载队列');
    selectTab('tasks', true);
    await refresh();
  }, true));
  variant.append(row);
  return variant;
}

function pickList(items, render) {
  const container = element('div', '', 'pick-list');
  for (const item of items) {
    const row = element('div', '', 'pick-row');
    const label = document.createElement('label');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    const name = item.name || item.title;
    checkbox.value = item.id || item.url;
    label.append(checkbox, element('span', name));
    row.append(label);
    render?.(item, row);
    container.append(row);
  }
  return container;
}

function selected(list) {
  return [...list.querySelectorAll('input:checked')].map(input => input.value);
}

function renderPlaylist(playlist) {
  const container = document.createElement('details');
  container.open = true;
  container.append(element('summary', playlist.title + ' · ' + playlist.entries.length + ' 项'));
  if (playlist.entries.length) {
    const list = pickList(playlist.entries);
    const buttons = element('div', '', 'row-actions');
    buttons.append(action('解析所选视频', async () => {
      await parseText(selected(list).join('\n'));
    }, true));
    container.append(list, buttons);
  }
  return container;
}

function renderShare(job, card) {
  openHeading(card, job.title || '网盘分享', job.platform);
  const changeDir = async directory => {
    await request('/api/share-dir', {job: job.id, directory});
    await refresh();
  };
  if (job.dirs.length) {
    const breadcrumb = element('div', '', 'row-actions');
    breadcrumb.append(action('返回上一级', () => changeDir(null)),
      element('span', job.dirs.map(item => item.name).join(' / '), 'muted'));
    card.append(breadcrumb);
  }
  if (job.note) card.append(element('p', job.note, 'metadata'));
  if (!job.entries.length) {
    card.append(element('p', '这个文件夹没有可列出的文件。', 'metadata'));
    return;
  }
  const list = pickList(job.entries, (item, row) => {
    if (item.isDir) row.append(action('打开文件夹', () => changeDir(item.id)));
    else row.append(element('span', bytes(item.size), 'muted'));
  });
  card.append(list);
  if (!job.note) {
    const buttons = element('div', '', 'row-actions');
    buttons.append(action('下载所选', async () => {
      const result = await request('/api/download-share', {job: job.id, entries: selected(list)});
      if (result.added) selectTab('tasks', true);
      notify('已添加 ' + result.added + ' 个任务' + (result.errors.length ? ' · ' + result.errors[0] : ''),
        result.errors.length > 0);
      await refresh();
    }, true));
    card.append(buttons);
  }
}

function renderJob(job) {
  const card = element('article', '', 'item');
  if (job.state === 'ready') {
    if (job.kind === 'share') renderShare(job, card);
    else {
      for (const [i, video] of (job.videos || []).entries()) card.append(renderVideo(video, job, i));
      if (job.playlist) card.append(renderPlaylist(job.playlist));
    }
  } else {
    const state = {pending: '解析中', error: '解析失败', password: '需要验证'}[job.state];
    openHeading(card, job.url, state, job.state === 'error' ? 'error' : '');
    if (job.error || job.status) card.append(element('p', job.error || job.status, 'metadata'));
    if (job.state === 'password') {
      const row = element('div', '', 'row-actions');
      const input = document.createElement('input');
      input.type = 'password';
      input.placeholder = job.label;
      input.setAttribute('aria-label', job.label);
      row.append(input, action('验证', async () => {
        await request('/api/share-password', {job: job.id, password: input.value});
        await refresh();
      }, true));
      card.append(row);
    }
  }
  return card;
}

function renderTask(task) {
  const card = element('article', '', 'item');
  openHeading(card, task.title, taskStates[task.state] || task.state,
    ['done', 'completed', 'exists'].includes(task.state) ? 'finished' : task.state === 'failed' ? 'error' : '');
  card.append(element('p', [task.platform, task.detail, task.file].filter(Boolean).join(' · '), 'metadata'));
  if (['queued', 'running', 'merging', 'paused'].includes(task.state)) {
    const progress = document.createElement('progress');
    progress.max = 1;
    const fraction = task.progress ?? (task.size > 0 ? task.downloaded / task.size : 0);
    progress.value = Math.min(1, fraction);
    progress.setAttribute('aria-label', '下载进度');
    card.append(progress);
    const counter = [Math.floor(progress.value * 100) + '%'];
    if (task.downloaded) counter.push(bytes(task.downloaded) + (task.size > 0 ? ' / ' + bytes(task.size) : ''));
    if (task.speed) counter.push(bytes(task.speed) + '/s');
    if (task.stage) counter.push(task.stage);
    card.append(element('p', counter.join(' · '), 'metadata'));
  }
  if (task.error) card.append(element('p', task.error, 'metadata error'));
  const buttons = element('div', '', 'row-actions');
  const controls = {
    queued: [['暂停', 'pause'], ['取消', 'cancel']],
    running: [['暂停', 'pause'], ['取消', 'cancel']],
    paused: [['继续', 'resume'], ['取消', 'cancel']],
    failed: [['重试', 'resume']],
    canceled: [['重试', 'resume']]
  };
  for (const [label, command] of controls[task.state] || []) {
    buttons.append(action(label, async () => {
      await request('/api/task-action', {task: task.id, action: command});
      await refresh();
    }));
  }
  if (buttons.childElementCount) card.append(buttons);
  return card;
}

function renderHistory(item) {
  const card = element('article', '', 'item');
  openHeading(card, item.title, item.platform);
  const date = new Date(item.ts * 1000).toLocaleString('zh-TW');
  card.append(element('p', [item.quality, bytes(item.size), date].filter(Boolean).join(' · '), 'metadata'));
  return card;
}

function listView(panel, render, empty) {
  const previous = new Map();
  const placeholder = element('p', empty, 'empty');
  return data => {
    const ids = new Set(data.map(item => item.id));
    for (const [id, {node}] of previous) {
      if (!ids.has(id)) {
        node.remove();
        previous.delete(id);
      }
    }
    for (const [index, item] of data.entries()) {
      let current = previous.get(item.id);
      const signature = JSON.stringify(item);
      if (!current || current.signature !== signature) {
        const node = render(item);
        if (current) {
          const focused = [...current.node.querySelectorAll('button')].indexOf(document.activeElement);
          current.node.replaceWith(node);
          if (focused >= 0) node.querySelectorAll('button')[focused]?.focus({preventScroll: true});
        }
        current = {node, signature};
        previous.set(item.id, current);
      }
      if (panel.children[index] !== current.node) panel.insertBefore(current.node, panel.children[index] || null);
    }
    if (data.length) {
      panel.querySelector('.empty')?.remove();
    } else if (!panel.firstElementChild) {
      panel.append(placeholder);
    }
  };
}

const showJobs = listView(get('results'), renderJob, '解析结果会显示在这里。');
const showTasks = listView(get('tasks'), renderTask, '下载任务会显示在这里。');
const showHistory = listView(get('history'), renderHistory, '已下载的文件会显示在这里。');

async function refresh() {
  const sequence = ++refreshSequence;
  const result = await request('/api/overview');
  if (sequence < appliedSequence) return;
  appliedSequence = sequence;
  get('service').classList.add('online');
  get('service').textContent = '本机服务运行中';
  get('directory').textContent = result.directory;
  const modules = [result.panError || '网盘引擎已就绪', result.ffmpeg ? '' : 'FFmpeg 未就绪'];
  get('pan-status').textContent = modules.filter(Boolean).join(' · ');
  get('result-count').textContent = result.jobs.length || '';
  get('task-count').textContent = result.tasks.length || '';
  showJobs(result.jobs);
  showTasks(result.tasks);
  showHistory(result.history);
}

async function poll() {
  try {
    await refresh();
  } catch {
    get('service').classList.remove('online');
    get('service').textContent = '与本机服务断开';
    get('pan-status').textContent = '与本机服务断开';
  } finally {
    setTimeout(poll, document.hidden ? 4000 : 1200);
  }
}

async function parseText(text) {
  await request('/api/parse', {text});
  selectTab('results', true);
  await refresh();
}

for (const [index, tab] of tabs.entries()) {
  tab.addEventListener('click', () => selectTab(tab.id.slice(4)));
  tab.addEventListener('keydown', event => {
    const keys = {ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1};
    if (!(event.key in keys)) return;
    event.preventDefault();
    selectTab(tabs[keys[event.key]].id.slice(4), true);
  });
}

get('parse-form').addEventListener('submit', async event => {
  event.preventDefault();
  get('parse').disabled = true;
  try {
    await parseText(get('source').value);
  } catch (error) {
    notify(error.message, true);
  } finally {
    get('parse').disabled = false;
  }
});
get('source').addEventListener('keydown', event => {
  if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
    event.preventDefault();
    get('parse-form').requestSubmit();
  }
});
get('paste').addEventListener('click', async () => {
  const source = get('source');
  try {
    const content = await navigator.clipboard.readText();
    source.setRangeText(content.slice(0, source.maxLength - source.value.length
      + source.selectionEnd - source.selectionStart), source.selectionStart, source.selectionEnd, 'end');
  } catch {
    notify('可在输入框中使用 ⌘V 粘贴', true);
  }
  source.focus();
});
get('folder').addEventListener('click', () => {
  request('/api/open-folder', {}).catch(error => notify(error.message, true));
});
poll();

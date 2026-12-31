import os, io, re, json, hashlib, zipfile, subprocess, datetime, sys
import urllib.request, urllib.parse

REPO = os.environ.get('REPO', '')
TOKEN = os.environ.get('GH_TOKEN', '')
DRY = os.environ.get('DRY') == '1'
ev = json.load(open(os.environ['EVENT_PATH']))
issue = ev['issue']
body = issue.get('body') or ''
SUB = issue['user']['login']
NUM = issue['number']
BR = (ev.get('repository') or {}).get('default_branch', 'main')
TODAY = datetime.date.today().isoformat()


def gh(path, method='GET', data=None):
    if DRY:
        return {}
    req = urllib.request.Request('https://api.github.com' + path, method=method,
                                 data=json.dumps(data).encode() if data else None)
    req.add_header('Authorization', 'Bearer ' + TOKEN)
    req.add_header('Accept', 'application/vnd.github+json')
    req.add_header('User-Agent', 'module-bot')
    with urllib.request.urlopen(req, timeout=60) as r:
        txt = r.read().decode()
    return json.loads(txt) if txt.strip() else {}


def say(text):
    print('[comment]', text)
    try:
        gh('/repos/%s/issues/%d/comments' % (REPO, NUM), 'POST', {'body': text})
    except Exception as e:
        print('comment failed', e)


def finish(msg, ok):
    say(msg)
    label = 'module-published' if ok else 'module-rejected'
    try:
        gh('/repos/%s/issues/%d/labels' % (REPO, NUM), 'POST', {'labels': [label]})
    except Exception as e:
        print('label failed', e)
    try:
        gh('/repos/%s/issues/%d' % (REPO, NUM), 'PATCH', {'state': 'closed'})
    except Exception as e:
        print('close failed', e)
    sys.exit(0)


def reject(msg):
    finish('❌ **发布失败**\n\n' + msg + '\n\n修改后重新提交 Issue 即可。', False)


# ---------- 解析表单 ----------
labels = [l['name'] for l in issue.get('labels', [])]
if 'module-published' in labels:
    print('该 Issue 已发布过，跳过')
    sys.exit(0)

sections, cur = {}, None
for line in body.splitlines():
    if line.startswith('### '):
        cur = line[4:].strip()
        sections[cur] = ''
    elif cur:
        sections[cur] += line + '\n'


def sec(*keys):
    for k, v in sections.items():
        for kk in keys:
            if kk in k:
                v = v.strip()
                return '' if v.strip() in ('_No response_', '') else v
    return ''


mid = sec('模块 ID', '模块ID', 'Module ID').strip().lower()
name = sec('模块名称')
ver = sec('版本号')
vcode = sec('versionCode', '版本代码')
summary = sec('一句话简介', '简介')
desc = sec('详细介绍', '介绍')
ulog = sec('更新日志')
author = sec('开发者') or SUB

if not re.match(r'^[a-z0-9][a-z0-9._-]{1,40}$', mid):
    reject('模块 ID 不合法：只能用小写字母、数字、`.`、`_`、`-`，2-41 位。')
if not name:
    reject('缺少「模块名称」。')
if not ver:
    reject('缺少「版本号」。')
if not re.match(r'^\d+$', vcode or ''):
    reject('versionCode 必须是整数（每次发布加 1，可用时间戳如 2026123101）。')
vcode = int(vcode)

m = re.search(r'https://github\.com/user-attachments/(?:files|assets)/[^\s\)\]<>"\']+', body)
if not m:
    m = re.search(r'https://[\w./\-]+\.apk[^\s\)\]<>"\']*', body)
if not m and DRY:
    m = re.search(r'file://\S+', body)
if not m:
    reject('没找到模块包：请在「模块包」一栏把 APK 文件拖进去（或粘贴 .apk 直链）。')
apk_url = m.group(0).rstrip(')].>,;')

# ---------- 权限与频率 ----------
feed = json.load(open('modules.json', encoding='utf-8'))
mods = feed.setdefault('modules', [])
old = next((x for x in mods if x.get('id') == mid), None)

is_maintainer = False
try:
    if not DRY:
        p = gh('/repos/%s/collaborators/%s/permission' % (REPO, SUB))
        is_maintainer = p.get('permission') in ('admin', 'maintain', 'write', 'triage')
except Exception:
    is_maintainer = False

if old and not is_maintainer and old.get('submitter') != SUB:
    reject('模块 `%s` 已由 @%s 发布。只有原作者或仓库维护者才能更新它。' % (mid, old.get('submitter', '?')))

if not is_maintainer:
    try:
        q = urllib.parse.quote('repo:%s label:module-published author:%s created:>=%s' % (REPO, SUB, TODAY))
        cnt = gh('/search/issues?q=' + q).get('total_count', 0)
        if cnt >= 2:
            reject('每人每天最多上传 2 个模块，你今天已达上限。')
    except Exception as e:
        print('rate check skipped', e)

# ---------- 下载与校验 ----------
try:
    if apk_url.startswith('file://'):
        data = open(apk_url[7:], 'rb').read()
    else:
        req = urllib.request.Request(apk_url, headers={'User-Agent': 'module-bot'})
        data = urllib.request.urlopen(req, timeout=180).read()
except Exception as e:
    reject('模块包下载失败：%s' % e)

if len(data) < 2048 or not data.startswith(b'PK'):
    reject('模块包不是有效的 APK 文件。')
if len(data) > 40 * 1024 * 1024:
    reject('模块包超过 40MB，请精简后重试。')

try:
    z = zipfile.ZipFile(io.BytesIO(data))
    names = set(z.namelist())
    manifest = z.read('AndroidManifest.xml')
except Exception as e:
    reject('APK 结构异常：%s' % e)

if 'classes.dex' not in names:
    reject('APK 缺少 classes.dex，无法作为 Xposed 模块运行。')
if b'xposedmodule' not in manifest and 'xposedmodule'.encode('utf-16-le') not in manifest:
    reject('APK 没有在 AndroidManifest 里声明 `xposedmodule`，不是 LSPosed 模块。')

md5 = hashlib.md5(data).hexdigest()
sha = hashlib.sha256(data).hexdigest()

# ---------- 写库 ----------
os.makedirs('modules', exist_ok=True)
open('modules/%s.apk' % mid, 'wb').write(data)

raw = 'https://raw.githubusercontent.com/%s/%s/modules/%s.apk' % (REPO, BR, mid)
entry = {
    'id': mid,
    'name': name,
    'summary': summary or name,
    'description': desc or summary,
    'author': author,
    'version': ver,
    'versionCode': vcode,
    'size': len(data),
    'md5': md5,
    'sha256': sha,
    'downloadUrl': raw,
    'updateLog': ulog,
    'submitter': SUB,
    'publishDate': TODAY,
    'sourceIssue': NUM,
}
if old:
    old.update(entry)
else:
    mods.append(entry)

feed['schema'] = 1
feed['updatedAt'] = TODAY
json.dump(feed, open('modules.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=2)

vj = json.load(open('versions.json', encoding='utf-8')) if os.path.exists('versions.json') else {}
vs = vj.setdefault('versions', {})
hist = vs.setdefault(mid, [])
rec = {'version': ver, 'versionCode': vcode, 'sha256': sha, 'date': TODAY}
hist = [h for h in hist if h.get('versionCode') != vcode] + [rec]
hist.sort(key=lambda h: h.get('versionCode', 0), reverse=True)
vs[mid] = hist
vj['schema'] = 1
vj['updatedAt'] = TODAY
json.dump(vj, open('versions.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=2)

if not DRY:
    subprocess.run(['git', 'add', '-A'], check=True)
    subprocess.run(['git', '-c', 'user.name=module-bot',
                    '-c', 'user.email=module-bot@users.noreply.github.com',
                    'commit', '-m', '发布模块 %s %s' % (mid, ver)], check=True)
    subprocess.run(['git', 'pull', '--rebase', '--autostash'], check=True)
    subprocess.run(['git', 'push'], check=True)

finish('✅ **发布成功**\n\n'
       '| 项目 | 值 |\n|---|---|\n'
       '| 模块 | %s (`%s`) |\n| 版本 | %s (versionCode %d) |\n'
       '| 大小 | %.1f KB |\n| md5 | `%s` |\n| sha256 | `%s` |\n'
       '| 下载 | %s |\n\n'
       '所有用户打开更新页 10 秒内即可看到该模块。' %
       (name, mid, ver, vcode, len(data) / 1024.0, md5, sha, raw), True)

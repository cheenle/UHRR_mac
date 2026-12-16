#!/usr/bin/env bash
# 一条命令打 Windows 发行包并发布 —— 在 macOS 仓库根目录执行。
#
#   ./dev_tools/release_windows.sh            # 全流程：上传源码 → VM 构建 → 校验 → 取回 → 提交 → 部署 → 验证
#   ./dev_tools/release_windows.sh --skip-build     # 跳过 VM 构建（用 VM 上已有的产物，仅取回+发布）
#   ./dev_tools/release_windows.sh --no-deploy      # 不部署网站（只出包 + 提交）
#   ./dev_tools/release_windows.sh --dry-run        # 只打印将要做什么
#
# 依赖：本地 ssh 能直连 ham.vlsc.net（再由它跳进 Win11 VM 192.168.122.133）。
# 版本号取自 packaging/windows/MRRC.iss 的 MyAppVersion，构建脚本会自动写进 version.txt。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

HOST="ham.vlsc.net"
VM_USER="cheenle"
VM_IP="192.168.122.133"
VM_REPO='C:\mrrc'
SRC_ZIP="dist/mrrc_build_src.zip"
LOCAL_EXE="dist/windows/MRRC-Setup.exe"
SITE_EXE="website/downloads/MRRC-Setup.exe"

SKIP_BUILD=0
NO_DEPLOY=0
DRY_RUN=0
for arg in "$@"; do
	case "$arg" in
	--skip-build) SKIP_BUILD=1 ;;
	--no-deploy) NO_DEPLOY=1 ;;
	--dry-run) DRY_RUN=1 ;;
	*)
		echo "未知参数: $arg"
		exit 2
		;;
	esac
done

log() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
ok() { printf '\033[1;32m✅ %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m⚠️  %s\033[0m\n' "$*"; }
run() { if [ "$DRY_RUN" = 1 ]; then echo "   [dry-run] $*"; else eval "$@"; fi; }

VERSION="$(grep -oE 'MyAppVersion "[^"]+"' packaging/windows/MRRC.iss | head -1 | sed 's/.*"\(.*\)"/\1/')"
[ -n "$VERSION" ] || {
	echo "无法从 MRRC.iss 读取版本号"
	exit 1
}
log "发行版本: V$VERSION"

# ---------- 0. 前置检查 ----------
source_ps1='. "$(dirname "$0")/vm.sh" 2>/dev/null || true'
vm() { ssh -o ConnectTimeout=10 "$HOST" "ssh -o BatchMode=yes -o StrictHostKeyChecking=no ${VM_USER}@${VM_IP} $1"; }
vm_ps() {
	local b64
	b64=$(python3 -c "import base64,sys; print(base64.b64encode(sys.argv[1].encode('utf-16-le')).decode())" \
		"\$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; $1")
	ssh -o ConnectTimeout=10 "$HOST" "ssh -o BatchMode=yes -o StrictHostKeyChecking=no ${VM_USER}@${VM_IP} powershell -NoProfile -EncodedCommand $b64"
}
# 直接调用 vm_ps（不经 run → eval）：eval 会把 PowerShell 的 $env / $LASTEXITCODE
# 当成 bash 变量再展开一次，set -u 下直接报 `env: 未绑定的变量`（V6.2.1 实测）。
run_vm_ps() {
	if [ "$DRY_RUN" = 1 ]; then
		echo "   [dry-run] vm_ps $1"
	else
		vm_ps "$1"
	fi
}

log "检查 $HOST / Win11 VM 可达性"
if [ "$DRY_RUN" = 0 ]; then
	vm 'hostname' >/dev/null 2>&1 || {
		echo "❌ 无法连接 ${HOST}（网络/DDNS？）"
		exit 1
	}
	vm_ps 'hostname' >/dev/null 2>&1 || {
		echo "❌ 无法连接 Win11 VM ${VM_IP}"
		exit 1
	}
	ok "构建机可达"
fi

# ---------- 0.5 安装包内置件门禁（frpc）----------
# 必须在打源码包之前跑：源码包只收 git 跟踪文件（git ls-files），而 packaging/payload/
# 是构建输入、**不入库**（入库的是 packaging/payload.lock 的版本与哈希），所以要显式带上。
# 缺了它构建照样“成功”，但装出来的包接不进 Cloud Hub（_cloud_fleet_dir() 在安装目录下，
# 那里不会有任何 frpc）—— 这正是本次发版的功能。
log "内置件门禁（frpc，按 packaging/payload.lock 校验）"
run "./dev_tools/fetch_payload.sh"

# ---------- 1. 源码包（git 跟踪文件 + DSP/wdsp 源码 + 构建所需运行时文件） ----------
if [ "$SKIP_BUILD" = 0 ]; then
	log "打包源码（含 DSP/wdsp 全部 .c/.h 与补丁）"
	run "venv/bin/python3 - <<'PY'
import json, os, subprocess, zipfile
excl = json.load(open('dev_tools/release_src_excludes.json'))['exclude_prefixes']
tracked=[f for f in subprocess.run(['git','ls-files'],capture_output=True,text=True).stdout.split('\\n') if f and os.path.isfile(f)]
tracked=[f for f in tracked if not any(f.startswith(p) for p in excl)]
dsp=sorted(os.path.join('DSP/wdsp',f) for f in os.listdir('DSP/wdsp')
           if f.endswith(('.c','.h','.md','.sh')) or f.startswith(('Makefile','makefile')))
extra=[f for f in ('win_pack.md','memory_channels.json','windows/MRRC.conf.template') if os.path.isfile(f)]
# MRRC_users.db 是明文口令文件（"username password" 每行一条）。它既不该进安装包
# （spec 已移除，见 RC-005），也没必要送上构建机 —— 构建机留着它就是一份可被顺手带走的凭据。
# 内置件（frpc）不入库，按 lock 显式加进源码包；缺一个就停 —— 别把一个接不进云端的包发出去。
lock=[l.split() for l in open('packaging/payload.lock',encoding='utf-8').read().splitlines()
      if l.strip() and not l.lstrip().startswith('#')]
lock=[e for e in lock if len(e)>=3]
payload=['packaging/payload/'+e[0] for e in lock]
missing=[p for p in payload if not os.path.isfile(p)]
if missing:
    raise SystemExit('安装包内置件缺失（跑 dev_tools/fetch_payload.sh）：'+', '.join(missing))
files=sorted(set(tracked+[f for f in dsp if os.path.isfile(f)]+extra+payload))
out='$SRC_ZIP'
if os.path.exists(out): os.remove(out)
with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED,compresslevel=9) as z:
    for f in files: z.write(f,f)
print(f'源码包 {len(files)} 文件 / {os.path.getsize(out)/1e6:.1f} MB（已排除 {excl}）')
PY"

	log "上传源码到 $HOST → VM"
	run "scp -q $SRC_ZIP $HOST:/tmp/mrrc_build_src.zip"
	run "ssh $HOST 'scp -q -o BatchMode=yes /tmp/mrrc_build_src.zip ${VM_USER}@${VM_IP}:C:/tmp/mrrc_build_src.zip'"

	log "VM 上构建（解压 → PyInstaller → Inno Setup）"
	# 构建失败必须中止：V6.2.1 实测 build.ps1 在 unittest 步挂掉（exit=1），旧脚本只把
	# `build exit=1` 打进日志就继续跑，把上版遗留的 6.2.0 exe 当 6.2.1 发了出去。
	# 现在：非 0 → throw（ssh 非 0 退出 → set -e 中止）；并核对产物里的 version.txt。
	run_vm_ps "Set-Location '${VM_REPO}'; Expand-Archive -Path C:\\tmp\\mrrc_build_src.zip -DestinationPath '${VM_REPO}' -Force; \$env:PATH='${VM_REPO}\\venv\\Scripts;'+\$env:PATH; powershell -NoProfile -ExecutionPolicy Bypass -File packaging\\windows\\build.ps1 > C:\\tmp\\build_release.log 2>&1; \$rc=\$LASTEXITCODE; Get-Content C:\\tmp\\build_release.log -Tail 3; 'build exit=' + \$rc; if (\$rc -ne 0) { Get-Content C:\\tmp\\build_release.log -Tail 30; throw \"build.ps1 failed (exit=\$rc)\" }; \$v=(Get-Content '${VM_REPO}\\dist\\windows\\MRRC\\version.txt' -Raw).Trim(); if (\$v -ne '${VERSION}') { throw \"product version.txt is '\$v', expected '${VERSION}'\" }; 'product version.txt=' + \$v"

	log "VM 上跑热修通道验收（在打包产物上）"
	run_vm_ps "Set-Location '${VM_REPO}'; & '${VM_REPO}\\venv\\Scripts\\python.exe' packaging\\hotfix\\verify_hotfix.py --app '${VM_REPO}\\dist\\windows\\MRRC' --repo '${VM_REPO}' 2>&1 | Select-Object -Last 12; if (\$LASTEXITCODE -ne 0) { throw \"verify_hotfix failed (exit=\$LASTEXITCODE)\" }"
fi

# ---------- 2. 取回产物 ----------
log "取回 MRRC-Setup.exe"
run "ssh $HOST 'scp -q -o BatchMode=yes ${VM_USER}@${VM_IP}:C:/mrrc/dist/windows/MRRC-Setup.exe /tmp/MRRC-Setup-release.exe'"
run "scp -q $HOST:/tmp/MRRC-Setup-release.exe $LOCAL_EXE"
if [ "$DRY_RUN" = 0 ]; then
	SHA="$(shasum -a 256 "$LOCAL_EXE" | awk '{print $1}')"
	SIZE="$(stat -f%z "$LOCAL_EXE")"
	ok "产物 $SIZE bytes  SHA256 $SHA"

	# 上一版留档，供 latest.json 的 previous 段（【回退到上一版】按钮）。
	# 必须在用新包覆盖 $SITE_EXE **之前**做：原来这一步排在覆盖之后，归档到的是
	# 刚取回的新包 —— 于是站上会出现一个名字写着上一版、字节却是新版的 exe，
	# 而 make_latest_json.py 是事后算哈希的，所以 sha 还对得上：用户点【回退】
	# 会静默装上新版，没有任何报错。
	PREV="$(python3 -c "import json;print(json.load(open('website/downloads/latest.json')).get('latest',''))" 2>/dev/null || true)"
	# 产物身份闸门：构建失败/没产出新包时，取回的会是上一版的旧 exe（V6.2.1 实测：
	# VM 上 unittest 失败，旧脚本仍把 6.2.0 的 exe 命名成 6.2.1 发了出去，SHA 与上一版相同）。
	if [ -n "$PREV" ] && [ "$PREV" != "$VERSION" ]; then
		PREV_EXE="website/downloads/MRRC-Setup-${PREV}.exe"
		if [ -f "$PREV_EXE" ]; then
			PREV_SHA="$(shasum -a 256 "$PREV_EXE" | awk '{print $1}')"
			if [ "$SHA" = "$PREV_SHA" ]; then
				echo "❌ 取回产物与上一版 ${PREV} 的 exe 逐字节相同（SHA ${SHA}）—— 构建没有产出新包，拒绝发布"
				exit 1
			fi
		fi
	fi
	if [ -n "$PREV" ] && [ "$PREV" != "$VERSION" ]; then
		ARCH="website/downloads/MRRC-Setup-${PREV}.exe"
		if [ -f "$ARCH" ]; then
			# 已入库的历史归档不得覆盖 —— 它是回退入口的唯一凭据。
			ok "上一版归档已存在（$(basename "$ARCH")，$(stat -f%z "$ARCH") bytes），不覆盖"
		elif [ -f "$SITE_EXE" ]; then
			cp "$SITE_EXE" "$ARCH"
			ok "已把当前线上包归档为 MRRC-Setup-${PREV}.exe（回退用）"
		else
			warn "找不到可归档的上一版包（$ARCH 与 $SITE_EXE 都不在）—— latest.json 将没有回退入口"
		fi
	fi

	cp "$LOCAL_EXE" "$SITE_EXE"
	ok "已放入 $SITE_EXE"
fi

# ---------- 3. 提交 + 部署 + 线上验证 ----------
if [ "$NO_DEPLOY" = 0 ]; then
	log "产物归档（带版本名）并生成升级清单 latest.json"
	if [ "$DRY_RUN" = 0 ]; then
		# PREV 已在取回产物那一步算过（归档必须早于覆盖 ${SITE_EXE}，见那里的注释）。
		venv/bin/python3 dev_tools/make_latest_json.py --version "$VERSION" \
			--installer "$LOCAL_EXE" --previous "${PREV:-}" --notes "${RELEASE_NOTES:-Windows 安装包 $VERSION}" |
			tail -20
		ok "latest.json 已生成（installer 指向带版本名产物）"
	fi

	log "提交并推送"
	run "git add -A packaging/windows/MRRC.iss www/ README.md CHANGELOG.md website/ dist/RELEASE-${VERSION}.md 2>/dev/null || true"
	run "git add -A website/downloads/MRRC-Setup.exe website/downloads/MRRC-Setup-*.exe website/downloads/latest.json"
	# 多个 -m 而不是一个带 \n 的字符串：bash 的双引号**不**解释 \n，
	# 原来那样写会把字面量反斜杠+n 塞进提交标题，git log 里是一行乱码。
	# git 会用空行连接多个 -m，正好是"标题 + 正文 + 署名"的形状。
	run "git commit -q \
		-m 'release: Windows V${VERSION} 安装包' \
		-m '产物 $(stat -f%z "$LOCAL_EXE" 2>/dev/null || echo ?) bytes；SHA256 $(shasum -a 256 "$LOCAL_EXE" 2>/dev/null | awk '{print $1}')' \
		-m 'Co-Authored-By: Pi <noreply@pi.dev>' || true"
	# 发版提交可能落在特性分支（本仓的 hub 工作在 feat/hub）：`git push origin main` 推的是
	# **本地 main 分支**，不是当前分支 —— 不先把 main 快进过去，push 就只会说
	# "Everything up-to-date"，提交根本没上去（windows-installer 技能里点名的坑）。
	CUR_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
	if [ "$CUR_BRANCH" != "main" ] && git merge-base --is-ancestor main "$CUR_BRANCH" 2>/dev/null; then
		# 必须走 run：--dry-run 下 `git branch -f` 会**真的**把 main 移过去
		# （2026-10-06 实测命中：一次 dry-run 把本地 main 从 456ce20 挪到了当轮提交）。
		# if 里的判据（merge-base --is-ancestor）是只读的，留在原地没关系。
		run "git branch -f main \"$CUR_BRANCH\""
		run "ok \"main 已快进到 ${CUR_BRANCH}（发版提交在特性分支上，否则推不上去）\""
	fi
	run "git push -q origin main"
	if [ "$CUR_BRANCH" != "main" ]; then
		run "git push -q origin \"$CUR_BRANCH\""
	fi
	run "git rev-parse HEAD"

	log "部署网站"
	run "./deploy_website.sh 2>&1 | tail -5"

	log "线上验证（下载并比对 SHA256）"
	if [ "$DRY_RUN" = 0 ]; then
		curl -s -o /tmp/dl_verify.exe https://www.vlsc.net/mrrc/downloads/MRRC-Setup.exe
		LIVE_SHA="$(shasum -a 256 /tmp/dl_verify.exe | awk '{print $1}')"
		if [ "$LIVE_SHA" = "$SHA" ]; then ok "线上文件与本地逐字节一致（${LIVE_SHA}）"; else
			echo "❌ 线上 SHA256 不一致：$LIVE_SHA"
			exit 1
		fi
		curl -s https://www.vlsc.net/mrrc/ | grep -oE "V${VERSION}[^<]*" | head -3 || true
		curl -s https://www.vlsc.net/mrrc/downloads/latest.json | python3 -c "
import json, sys
m = json.load(sys.stdin)
print('线上 latest.json →', m.get('latest'), '| installer', m.get('installer', {}).get('url', '')[-28:],
      '| previous', (m.get('previous') or {}).get('version'))" || true
	fi
fi

ok "完成：V$VERSION"
echo
echo "热修补丁（以后修 bug 用这个，不重装）："
echo "  python3 packaging/hotfix/make_hotfix.py --version ${VERSION%.*}.$((${VERSION##*.} + 1)) www/controls.js wdsp_wrapper.py"
echo "  cp dist/hotfix/* website/downloads/ && ./deploy_website.sh"

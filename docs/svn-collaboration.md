# SVN 协作使用说明（2026-12-06）

状态：账号与权限已配置，待重启 svnserve 生效｜面向：组员（TortoiseSVN/命令行）

## 1. 地址与账号

| 项 | 值 |
|---|---|
| 仓库地址 | svn://192.168.1.177:3690 |
| 主干（只读） | svn://192.168.1.177:3690/trunk |
| 分支（可写） | svn://192.168.1.177:3690/branches/<名字> |
| 标签（只读） | svn://192.168.1.177:3690/tags |

账号：lead / dev01 / dev02（初始密码单独发给本人，不在文档或仓库里保存）。
> 新增组员：在开发机编辑 /home/Nain_an/Games/WSCF/.svn-repo/conf/passwd 加一行（用户名 = 密码），
> 再在 conf/authz 的 [groups] devs 里加用户名，然后重启 svnserve。
> 改密码同理，改完重启服务。

## 2. 权限矩阵（重启后生效）

| 路径 | 匿名 | lead / dev01 / dev02 |
|---|---|---|
| /（根） | 无 | 只读 |
| /trunk | 无 | 只读（主干只由 git 同步写入，任何人不能直接提交） |
| /branches | 无 | 读写（组员在这里提交） |
| /tags | 无 | 只读 |

## 3. 工作流（组员）

1. 建分支（由 lead 建，或组员建）：
~~~bash
svn copy svn://192.168.1.177:3690/trunk svn://192.168.1.177:3690/branches/<你的名字>-<功能> -m "branch: <功能>" --username dev01
~~~
2. 检出分支，改代码、提交：
~~~bash
svn checkout svn://192.168.1.177:3690/branches/<分支> wscf-<功能>
svn status
svn add <新文件>
svn commit -m "feat: xxx" --username dev01
~~~
3. 提交后通知 lead；不要改 /trunk，也不要在别人的分支里提交。

## 4. 工作流（lead 合并到主干）

主干永远由 git 驱动：SVN 分支合进 git → git commit → 自动同步 trunk。

~~~bash
# 1) 导出分支差异
svn diff svn://192.168.1.177:3690/branches/<分支> > /tmp/feature.patch

# 2) 在开发机 git 仓库里应用并审查
cd /home/Nain_an/Games/WSCF
git switch -c merge/<分支>
git apply --3way /tmp/feature.patch
git add -A && git commit -m "merge: <功能>（来自 SVN 分支 <分支>）"

# 3) 合并回 master（阶段点）
git switch master && git merge --no-ff merge/<分支>

# 4) git commit 触发 post-commit 自动同步 SVN trunk；未触发时手动：
bash scripts/sync-to-svn.sh

# 5) 打阶段 tag
bash scripts/sync-to-svn.sh --tag=v0.4-<阶段>
git tag v0.4-<阶段>
~~~

合并后可保留分支作历史；继续开发时由 lead 从最新 trunk 重建分支。

## 5. 安全与限制

- trunk 只读：组员无法直接提交主干，主干只接受 git 同步；
- 匿名访问已关闭，所有访问需账号；
- /branches 可写，但没有自动 merge，冲突/取舍由 lead 在 git 侧处理；
- 开发机 .177 关机/睡眠时 SVN 不可用（建议后续把 SVN 迁到 .156 常开）；
- 备份：.svn-repo 目录 + git 仓库/tag + .156:/home/wscf/backup/ 归档；
- 回滚：git checkout 旧 tag 后 scripts/sync-to-svn.sh，或 scripts/svn-rollback.sh（仅 SVN 快照，git 不变）。

## 5.1 常见问题：能读不能提交（认证失败）

如果组员**能 checkout/update，但 commit 报"认证失败"**，先检查 svnserve 启动参数：
- 旧版 start-svnserve.sh 带了 `-R`（--read-only），会强制只读，导致所有写操作被服务器拒绝；
- 正确启动不应带 `-R`；确认后重启（见 §6）。

## 6. 运维命令（在开发机真实终端执行）

~~~bash
cd /home/Nain_an/Games/WSCF
pkill -x svnserve; sleep 1
bash scripts/start-svnserve.sh
bash scripts/start-svnserve.sh --status
tail -20 .svn-repo/svnserve.log
~~~

> 本次配置：conf/svnserve.conf（anon-access=none、password-db、authz-db、realm=wscf）、
> conf/passwd（3 个账号）、conf/authz（trunk 只读 / branches 可写 / tags 只读）。

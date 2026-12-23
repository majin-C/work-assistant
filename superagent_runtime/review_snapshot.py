"""独立索引记录可交付文件，不修改用户的暂存区、分支或提交历史。"""

import re

from .docker_sandbox import execute, workspace_sandbox


def review_snapshot(job, args):
    sandbox = workspace_sandbox(job)
    # 工作区没有仓库时，使用工作区外的私有对象库。GitHub 项目与发布使用同一基准提交。
    # 每次重新构建临时索引，包含新增、删除与未暂存文件，不采纳开发者暂存的旧内容。
    script = """
    set -eu
    if [ -z "$1" ]; then
        export GIT_DIR="$HOME/.superagent-review.git"
        git init --bare --quiet --template= "$GIT_DIR"
        export GIT_WORK_TREE=/workspace
    fi
    tmp=$(mktemp -d)
    trap 'rm -f "$tmp/index" "$tmp/index.lock" "$tmp/diff"; rmdir "$tmp"' EXIT
    export GIT_INDEX_FILE="$tmp/index"
    if [ -n "$1" ]; then git read-tree "$1"; fi
    git add -A
    tree=$(git write-tree)
    echo "$tree"
    if [ -n "$2" ]; then
        git diff --no-ext-diff --no-textconv --no-renames "$2" "$tree" -- > "$tmp/diff"
        test "$(wc -c < "$tmp/diff")" -le 262144
        cat "$tmp/diff"
    fi
    """
    raw = execute(sandbox, "/bin/sh", "-c", script, "review", args["repository_base"] or "",
                  args["base"] or "", timeout=120)
    tree, _, diff = raw.partition(b"\n")
    if not re.fullmatch(rb"[0-9a-f]{40,64}", tree):
        raise RuntimeError("未能确认审查版本")
    return {"tree": tree.decode(), "diff": diff.decode("utf-8", "replace")}

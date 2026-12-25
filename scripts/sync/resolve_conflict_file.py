#!/usr/bin/env python3
"""
对合并冲突文件做结构化自动解决，仅处理确定性安全的类型。

- import 块：两侧并集、去重
- 一侧为空（纯新增或纯删除）
- 两侧都是函数/类定义且名称不同
- 两侧都是 JSON 键值行

其余冲突块保留原样并返回非零，交给上层开 issue 人工处理。
"""
import re
import sys

IMPORT_RE = re.compile(r'^\s*(?:import\s|from\s+\S+\s+import\s)')
DEF_RE = re.compile(r'^\s*(?:async\s+def|def|class)\s+(\w+)')
KV_RE = re.compile(r'^\s*"[^"]+"\s*:')


def can_union(ours, theirs):
    o = [line for line in ours if line.strip()]
    t = [line for line in theirs if line.strip()]
    if not o or not t:
        return True
    if all(IMPORT_RE.match(line) for line in o) and all(IMPORT_RE.match(line) for line in t):
        return True
    mo = DEF_RE.match(o[0])
    mt = DEF_RE.match(t[0])
    if mo and mt and mo.group(1) != mt.group(1):
        return True
    if all(KV_RE.match(line) for line in o) and all(KV_RE.match(line) for line in t):
        return True
    return False


def dedupe(ours, theirs):
    seen = set()
    out = []
    for line in list(ours) + list(theirs):
        key = line.strip()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(line)
    return out


def union(ours, theirs):
    o = [line for line in ours if line.strip()]
    t = [line for line in theirs if line.strip()]
    if not o:
        return list(theirs)
    if not t:
        return list(ours)
    if all(IMPORT_RE.match(line) for line in o) and all(IMPORT_RE.match(line) for line in t):
        return dedupe(ours, theirs)
    if all(KV_RE.match(line) for line in o) and all(KV_RE.match(line) for line in t):
        return dedupe(ours, theirs)
    # 不同名称的函数/类定义是两个独立代码块：必须原样保留两侧全部行。
    # 不能按行去重，否则 try/except/continue 等两侧相同的行会被误删。
    out = list(ours)
    if out and out[-1].strip() and theirs and theirs[0].strip():
        out.append("\r\n" if out[-1].endswith("\r\n") else "\n")
    out.extend(theirs)
    return out


def resolve(path):
    with open(path, encoding='utf-8') as f:
        lines = f.readlines()
    out = []
    i = 0
    total = 0
    unresolved = 0
    while i < len(lines):
        if lines[i].startswith('<<<<<<<'):
            total += 1
            ours = []
            i += 1
            while not lines[i].startswith('======='):
                ours.append(lines[i])
                i += 1
            i += 1
            theirs = []
            while not lines[i].startswith('>>>>>>>'):
                theirs.append(lines[i])
                i += 1
            i += 1
            if can_union(ours, theirs):
                out.extend(union(ours, theirs))
            else:
                unresolved += 1
                out.append('<<<<<<< HEAD\n')
                out.extend(ours)
                out.append('=======\n')
                out.extend(theirs)
                out.append('>>>>>>> upstream\n')
        else:
            out.append(lines[i])
            i += 1
    if unresolved == 0:
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.writelines(out)
    print(f'{path}: blocks={total} unresolved={unresolved}')
    return 0 if unresolved == 0 else 1


if __name__ == '__main__':
    sys.exit(resolve(sys.argv[1]))

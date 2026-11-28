# OpenCode 插件踩坑清单（validate.ts）

本文记录 `.opencode/plugins/validate.ts` 开发与联调中**真实踩过**的坑，供后续维护插件时对照。

- 插件职责：监听 `tool.execute.after`，当 `write` / `edit` 写入 `knowledge/articles/*.json` 后，调用 `hooks/validate_json.py` 校验，并把结果追加到工具输出。
- 运行环境：OpenCode 内置 Bun 运行时；插件在 server 进程内执行。
- 相关文件：`.opencode/plugins/validate.ts`、`hooks/validate_json.py`、`.opencode/package.json`。

## 1. 卡死与阻塞

### 1.1 用 `.quiet()` 导致 Agent 卡死

- **症状**：工具执行后 Agent 长时间无响应，会话像被挂起。
- **根因**：`.quiet()` 改变子进程 stdio 的转发方式（只缓冲、不再写当前进程 stdout/stderr）。在 OpenCode 的 Bun server 环境中会破坏正常的输出/等待路径。
- **对策**：只用 `.nothrow()`，不要用 `.quiet()`。需要输出时从 `BunShellOutput` 读取，不靠 stdio 转发。

### 1.2 隐形 `.quiet()`：`.text()` / `.json()` 会自动调用它

- **症状**：明明没写 `.quiet()`，仍然卡死。
- **根因**：`BunShellPromise` 的 `.text()`、`.json()`、`.lines()`、`.arrayBuffer()`、`.blob()` 在类型定义里明确注明**会自动调用 `quiet()`**。
- **对策**：不要用这些便捷方法读结果。直接 `await` 拿到 `BunShellOutput`，再用 `result.stdout.toString()` / `result.stderr.toString()` / `result.exitCode`。

```ts
// 错误：.text() 内部会 quiet()
const out = await $(`python3 ${script} ${file}`).nothrow().text()

// 正确：只 nothrow，读 BunShellOutput
const result = await $(`python3 ${script} ${file}`).nothrow()
if (result.exitCode !== 0) {
  const detail = result.stderr.toString().trim()
}
```

### 1.3 误以为 `.quiet()` 能防报错

- **症状**：加了 `.quiet()`，校验失败时仍然抛异常。
- **根因**：`.quiet()` 只管输出转发，跟退出码/异常无关；默认情况下非 0 退出码仍会抛。
- **对策**：错误语义交给 `.nothrow()`，异常兜底交给 `try/catch`，两者叠加，不可互相替代。

### 1.4 hook 抛异常会中断 Agent

- **症状**：文件已写入成功，但该工具被标记失败，Agent 本轮中断或卡住等待。
- **根因**：`tool.execute.after` 的 Promise 被 await，未捕获异常会冒泡进工具执行/会话循环；unhandled rejection 还可能影响插件运行时。
- **对策**：整个钩子用 `try/catch` 包裹，`catch` 内再包一层 `try`（防止 `output` 不可写时二次抛出）。任何失败都降级为在 `output.output` 追加一条提示，绝不抛出。

## 2. 路径与触发

### 2.1 校验从不触发且无报错

- **症状**：写入了文章 JSON，但校验器完全没跑，也没有任何日志。
- **根因**：`input.args` 的类型是 `any`，字段名随工具/版本而异（`file_path` / `filePath` / `path`）。只认一个键时，取不到就静默 `return`。
- **对策**：依次尝试多个键，取第一个非空字符串。

```ts
for (const key of ["file_path", "filePath", "path"]) {
  const value = record[key]
  if (typeof value === "string" && value.length > 0) return value
}
```

### 2.2 Windows 反斜杠导致匹配失败

- **症状**：路径判定永远为 false，插件不触发。
- **根因**：Windows 下 `args` 常带 `\`（如 `knowledge\articles\x.json`），按 `/` 分割会失败。
- **对策**：先用 `path.resolve` / `path.relative` 归一化，再用 `split(/[\\/]+/)` 切分。

### 2.3 相对路径解析到错误位置

- **症状**：文件明明在项目内，却判定为仓库外，或脚本路径找不到。
- **根因**：用 `process.cwd()` 做基准，而实际 cwd 与项目根未必一致。
- **对策**：以 `PluginInput.directory`（项目根）为基准解析相对路径，并用它拼接 `hooks/validate_json.py` 的绝对路径。

### 2.4 误伤派生物目录

- **症状**：`exports/` 等处的副本或子目录文件也触发了校验。
- **根因**：用 `path.includes("knowledge/articles")` 之类过宽的判断。
- **对策**：精确判断 relative 后的路径段为 `[knowledge, articles, <name>.json]`，且只匹配直接子级。

### 2.5 仓库外绝对路径被当成文章

- **症状**：校验器收到仓库外文件，报出莫名其妙的路径错误。
- **根因**：`path.relative(directory, filePath)` 返回以 `..` 开头时仍继续处理。
- **对策**：显式拒绝 `rel.startsWith("..") || path.isAbsolute(rel)`。

## 3. 环境与工具链

### 3.1 Windows 上没有 `python3`

- **症状**：命令直接失败，退出码 `9009`（命令未找到）。
- **根因**：本机只安装了 `python`（3.10.10），不存在 `python3`。
- **对策**：二选一：安装可用的 `python3`，或把命令改为 `python`，或在插件内做回退（先 `python3`，失败再 `python`）。当前实现按需求固定为 `python3`，使用前需确认环境。

### 3.2 用 PowerShell 回写源文件导致中文乱码

- **症状**：文件里的中文变成 `未产生输�?` 之类的替换字符。
- **根因**：`Get-Content -Raw | Set-Content` 在 PowerShell 5.1 下按 ANSI/GBK 重写 UTF-8 内容。
- **对策**：修改含中文的源文件一律使用 Write/Edit 工具，不要用 shell 管道回写。

### 3.3 局部变量遮蔽同名导入

- **症状**：TypeScript 报「used before declaration」或运行时 TDZ 错误。
- **根因**：写成 `const relative = relative(...)`，与 `import { relative } from "node:path"` 同名。
- **对策**：局部变量改名（如 `rel`），避免与导入符号同名。

### 3.4 默认导入依赖 esModuleInterop

- **症状**：`import path from "node:path"` 在缺少相关编译选项时类型报错。
- **根因**：仓库没有 `tsconfig.json`，默认导入的可用性不确定。
- **对策**：使用命名导入 `import { isAbsolute, join, relative, resolve } from "node:path"`。

### 3.5 本机无法做类型检查

- **症状**：无法运行 `tsc --noEmit`。
- **根因**：仓库与 `.opencode/` 均未安装 `typescript`，PATH 中也没有 `bun`。
- **对策**：如需类型验证，先在 `.opencode/` 安装 `typescript`（或使用带 `bun` 的环境），再执行类型检查；否则只能做静态审阅。

## 4. 仓库与生效

### 4.1 改了插件没反应

- **症状**：修改插件后行为不变。
- **根因**：OpenCode 的配置与插件只在启动时加载，不热重载。
- **对策**：修改后**退出并重启** OpenCode。

### 4.2 新克隆后插件加载失败

- **症状**：别人拉取仓库后插件无法加载，或依赖缺失。
- **根因**：`.opencode/.gitignore` 忽略了 `package.json`、`bun.lock`、`node_modules`。插件新增依赖时清单不会入库。
- **对策**：新增依赖时同步处理依赖声明与安装方式，或调整该忽略策略。

### 4.3 `output.metadata` 为空时崩溃

- **症状**：展开 `...output.metadata` 时报错。
- **根因**：`metadata` 可能为 `null` / `undefined`。
- **对策**：展开前兜底：`...(output.metadata ?? {})`。

### 4.4 误把钩子当门禁

- **症状**：期望 `tool.execute.after` 能阻止非法文件写入，结果文件依旧落盘。
- **根因**：`tool.execute.after` 是**事后**钩子，无法阻止或回滚已完成的写入。
- **对策**：本钩子的定位是「校验并提示」。真正的写入前拦截应使用 `tool.execute.before`，或依赖下游 gate 阶段。

## 5. 正确用法速查

```ts
import type { Plugin } from "@opencode-ai/plugin"
import { join, resolve } from "node:path"

function pickPath(args: unknown): string | undefined {
  if (args === null || typeof args !== "object") return undefined
  const record = args as Record<string, unknown>
  for (const key of ["file_path", "filePath", "path"]) {
    const value = record[key]
    if (typeof value === "string" && value.length > 0) return value
  }
  return undefined
}

export default (async ({ directory, $ }) => ({
  "tool.execute.after": async (input, output) => {
    try {
      if (input.tool !== "write" && input.tool !== "edit") return

      const rawPath = pickPath(input.args)
      if (!rawPath) return

      const filePath = resolve(directory, rawPath)
      if (!isArticleJson(directory, filePath)) return // 精确匹配见本文 §2，省略实现

      const script = join(directory, "hooks", "validate_json.py")
      const result = await $(`python3 ${script} ${filePath}`).nothrow()

      if (result.exitCode !== 0) {
        const detail = result.stderr.toString().trim() || "未产生输出"
        output.output += `\n\n[validate_json] 校验失败 (exit ${result.exitCode})\n${detail}`
        output.metadata = { ...(output.metadata ?? {}), validation: { ok: false } }
        return
      }
      output.output += `\n\n[validate_json] 校验通过 ${filePath}`
    } catch {
      // 兜底，绝不向上抛
    }
  },
})) satisfies Plugin
```

## 6. 关键 API 备忘

- `Plugin = (input: PluginInput, options?) => Promise<Hooks>`；`.opencode/plugins/*.ts` 自动发现，默认导出必须是函数。
- `PluginInput.directory`：项目根，用于路径解析与脚本定位。
- `PluginInput.$`：Bun Shell 模板标签；插值会被自动转义。
- `Hooks["tool.execute.after"]`：`(input: { tool, sessionID, callID, args }, output: { title, output, metadata }) => Promise<void>`，原地修改 `output`，不返回值。
- `BunShell.nothrow()` / `BunShellPromise.nothrow()`：关闭「非 0 退出码抛异常」。
- `BunShellOutput`：`{ stdout: Buffer, stderr: Buffer, exitCode: number }`。
- `BunShellPromise.quiet()`：仅停止 stdio 转发，**在 OpenCode 中会导致卡死，禁用**。

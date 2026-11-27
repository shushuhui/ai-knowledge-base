import type { Plugin } from "@opencode-ai/plugin"
import { isAbsolute, join, relative, resolve } from "node:path"

const WRITE_TOOLS = new Set(["write", "edit"])
const ARTICLES_SEGMENTS = ["knowledge", "articles"]
const VALIDATE_SCRIPT_SEGMENTS = ["hooks", "validate_json.py"]

function resolveFileArgument(args: unknown): string | undefined {
  if (args === null || typeof args !== "object") return undefined
  const record = args as Record<string, unknown>
  for (const key of ["file_path", "filePath", "path"]) {
    const value = record[key]
    if (typeof value === "string" && value.length > 0) return value
  }
  return undefined
}

function toAbsolute(directory: string, filePath: string): string {
  return isAbsolute(filePath) ? filePath : resolve(directory, filePath)
}

function isArticleJson(directory: string, filePath: string): boolean {
  const rel = relative(directory, filePath)
  if (rel.startsWith("..") || isAbsolute(rel)) return false

  const segments = rel.split(/[\\/]+/)
  return (
    segments.length === ARTICLES_SEGMENTS.length + 1 &&
    segments[0] === ARTICLES_SEGMENTS[0] &&
    segments[1] === ARTICLES_SEGMENTS[1] &&
    segments[2].endsWith(".json")
  )
}

function banner(message: string): string {
  return `\n\n[validate_json] ${message}`
}

export default (async ({ directory, $ }) => {
  return {
    "tool.execute.after": async (input, output) => {
      try {
        if (!WRITE_TOOLS.has(input.tool)) return

        const rawPath = resolveFileArgument(input.args)
        if (!rawPath) return

        const filePath = toAbsolute(directory, rawPath)
        if (!isArticleJson(directory, filePath)) return

        const scriptPath = join(directory, ...VALIDATE_SCRIPT_SEGMENTS)

        const result = await $(`python3 ${scriptPath} ${filePath}`).nothrow()

        const stdout = result.stdout.toString().trim()
        const stderr = result.stderr.toString().trim()

        if (result.exitCode !== 0) {
          const detail = stderr || stdout || "未产生输出"
          output.output = `${output.output}${banner(
            `校验失败 (exit ${result.exitCode}) ${filePath}\n${detail}`,
          )}`
          output.metadata = {
            ...(output.metadata ?? {}),
            validation: { ok: false, exitCode: result.exitCode, file: filePath },
          }
          return
        }

        output.output = `${output.output}${banner(`校验通过 ${filePath}`)}`
        output.metadata = {
          ...(output.metadata ?? {}),
          validation: { ok: true, exitCode: 0, file: filePath },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        try {
          output.output = `${output.output}${banner(`插件执行异常: ${message}`)}`
        } catch {
          return
        }
      }
    },
  }
}) satisfies Plugin

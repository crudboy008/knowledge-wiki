const modelUnavailable = 'DeepSeek V4.1 Flash 官方密钥未配置，填写本机 .env 后重启服务。已有知识可阅读。'

export function readModelRoute() {
  // 页面仅公开外发目的地和密钥配置状态。未注入的隔离页面使用中性目的地。
  const destination = globalThis.document?.querySelector?.<HTMLMetaElement>('meta[name="wiki-model-route"]')?.content.trim()
  const readiness = globalThis.document?.querySelector?.<HTMLMetaElement>('meta[name="wiki-model-ready"]')?.content
  const unavailable = globalThis.document?.querySelector?.<HTMLMetaElement>('meta[name="wiki-model-unavailable"]')?.content.trim()
  return { destination: destination || '当前配置的模型服务', ready: readiness !== 'false', unavailable: unavailable || modelUnavailable }
}

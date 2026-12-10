// 前端统一的接口地址与轮询工具。
// · apiUrl：本机开发时 BASE 为空（走 Vite 代理 /api），部署到 https://域名/crypto/ 时 BASE 为 '/crypto'（由 Vite 的 base 注入）。
// · poll：页签可见才轮询；页签切到后台就暂停，切回来立刻补一次；最短间隔不低于 minMs。
//   公网站点按 IP 限流（60r/m），这是为了让"一个人开着几个页面"也远低于限流线。
export const BASE = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')
export const apiUrl = (p) => BASE + p

// poll(fn, { dev, prod })：dev = 本机 npm run dev 时的间隔（毫秒，你自己看盘用，可以快）；
// prod = 构建上线后的间隔（公网按 IP 限流，必须慢），且强制不低于 minMs（默认 30 秒）。
// 页签不可见时暂停，切回来立刻补一次。
export function poll(fn, { dev = 10000, prod = 60000, minMs = 30000 } = {}) {
  const interval = import.meta.env.DEV ? Math.max(2000, dev) : Math.max(prod, minMs)
  let timer = null
  const tick = () => { if (document.visibilityState === 'visible') fn() }
  const start = () => { if (!timer) timer = setInterval(tick, interval) }
  const stop = () => { if (timer) { clearInterval(timer); timer = null } }
  const onVis = () => { if (document.visibilityState === 'visible') { fn(); start() } else stop() }
  document.addEventListener('visibilitychange', onVis)
  fn(); start()
  return () => { stop(); document.removeEventListener('visibilitychange', onVis) }
}

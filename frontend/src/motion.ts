/** 球形标志只消费真实业务状态，计时仅驱动光效与位移。 */
export type OrbState = 'idle' | 'jumping' | 'success' | 'failed' | 'stopped'
const frames = new WeakMap<HTMLElement, number>()
const clamp = (x: number) => Math.max(0, Math.min(1, x))
const ease = (x: number) => x * x * (3 - 2 * x)
const alarmProps = ['--tremor', '--red-glow', '--spread', '--wave', '--radius']

function alarm(ball: HTMLElement, ms: number) {
  const f = ms / 560
  if (f >= 3) {
    for (const prop of alarmProps) ball.style.removeProperty(prop)
    return false
  }
  const phase = f % 1, angle = Math.PI * phase, tail = ease(clamp((f - 2) / .23))
  const burst = phase < .23 ? ease(phase / .23) : 1 - ease((phase - .23) / .77)
  const base = (.1 + .3 * tail) * ease(clamp(ms / 115))
  const shake = Math.sin(angle) ** .65, sway = shake * Math.sin(7 * angle)
  ball.style.setProperty('--red-glow', String(base + (.83 - base) * burst))
  ball.style.setProperty('--spread', String(.81 + burst * .25 + .19 * tail * (1 - burst)))
  ball.style.setProperty('--wave', String(.36 * Math.sin(angle) ** 1.4))
  ball.style.setProperty('--radius', String(1 + .95 * ease(phase)))
  ball.style.setProperty('--tremor', `translate3d(${sway * 1.35}px,${shake * Math.sin(8 * angle) * .25}px,0) rotate(${sway * 1.6}deg)`)
  return true
}

export function setOrb(ball: HTMLElement, state: OrbState, startedAt = performance.now()) {
  const prior = frames.get(ball)
  if (prior !== undefined) cancelAnimationFrame(prior)
  frames.delete(ball)
  const part = (name: string) => ball.querySelector<HTMLElement>(name)!
  const core = part('.orb-core'), logo = part('.logo'), shadow = part('.shade')
  const shine = part('.shine i'), flare = part('.flare'), halo = part('.halo')
  if (ball.dataset.motion === 'jumping') {
    core.style.transform = logo.style.transform = ''
    shadow.style.opacity = '0'
  }
  ball.dataset.motion = state
  ball.toggleAttribute('data-alarm', state === 'failed')
  for (const prop of alarmProps) ball.style.removeProperty(prop)
  shine.style.opacity = flare.style.opacity = halo.style.opacity = '0'
  const quiet = window.matchMedia('(prefers-reduced-motion: reduce)')
  if (state === 'idle' || state === 'stopped' || !startedAt || quiet.matches) return
  function tick(now: number) {
    frames.delete(ball)
    if (!ball.isConnected) return
    const ms = Math.max(0, now - startedAt)
    if (quiet.matches) { setOrb(ball, state, 0); return }
    if (state === 'failed') {
      if (!alarm(ball, ms)) return
    } else if (state === 'jumping') {
      const u = ms % 700 / 700, p = clamp((u - .045) / .91)
      const height = 92 * p * (1 - p), k = Math.max(0, 1 - Math.min(u, 1 - u) * 14)
      core.style.transform = `translateY(${-height}px) scale(${1 + .105 * k},${1 - .14 * k})`
      logo.style.transform = `rotate(${360 * ms / 5600}deg)`
      shadow.style.transform = `scaleX(${1 - height * .024})`
      shadow.style.opacity = String(.93 - height * .032)
    } else {
      const p = clamp(ms / 680), light = p === 1 ? 0 : Math.sin(p * Math.PI)
      shine.style.transform = `translateX(${p * 50 - 25}px) rotate(27deg)`
      shine.style.opacity = String(light)
      halo.style.opacity = String(light * .92)
      flare.style.opacity = String(light ** 3)
      flare.style.transform = `rotate(-10deg) scale(${.45 + .6 * light})`
      if (p === 1) return
    }
    frames.set(ball, requestAnimationFrame(tick))
  }
  frames.set(ball, requestAnimationFrame(tick))
}

export function orb(state: OrbState, startedAt = performance.now()): HTMLSpanElement {
  const ball = document.createElement('span')
  ball.className = 'orb'
  ball.setAttribute('aria-hidden', 'true')
  // 固定装饰结构，不拼入业务文本。外层供构建轨道定位，球芯单独运动。
  ball.innerHTML = '<i class="shade"></i><i class="halo"></i><span class="orb-core">' +
    '<i class="alarm-layer aura"></i><i class="alarm-layer wave"></i><i class="alarm-layer rim"></i>' +
    '<i class="logo"></i><i class="alarm-layer wash"></i><i class="shine"><i></i></i><i class="flare"></i></span>'
  setOrb(ball, state, startedAt)
  return ball
}

const mods = import.meta.glob('./plugins/*.ts', { eager: true }) as Record<string, { name: string }>
export const names = Object.values(mods).map((m) => m.name).sort()

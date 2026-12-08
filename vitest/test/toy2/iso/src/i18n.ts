export async function load(lang: string): Promise<string> {
  return (await import(`./locales/${lang}.ts`)).default
}

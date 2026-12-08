import messages from './messages.json'

export function greet(name: string): string {
  return `${messages.hello}, ${name}`
}

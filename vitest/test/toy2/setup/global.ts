import { greeting } from './global-helper'
export default function setup({ provide }: any) {
  provide('greeting', greeting())
}

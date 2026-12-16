import { mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { describe, expect, it } from 'vitest'
import ModelReplacement from './ModelReplacement.vue'
import type { Route } from './types'

describe('выбывшая модель маршрута', () => {
  it('сохраняет выбор только разрешённых целей и допускает отзыв правила', async () => {
    const route = reactive({ id: 'r' } as Route)
    const w = mount(ModelReplacement, { props: { route, selected: ['retired', 'a', 'b'], available: ['a', 'b', 'foreign'] } })
    expect(route.modelFallback).toBeUndefined()
    expect(w.text()).toContain('включена')
    expect(w.text()).not.toContain('foreign')
    expect(w.find('[data-replace="a"]').text()).not.toContain('retired')
    await w.get('[data-fallback="default"]').setValue('a')
    await w.get('[data-replace="retired"]').setValue('b')
    await w.get('[data-fallback="enabled"]').setValue(false)
    expect(route.modelFallback).toEqual({ enabled: false, defaultModel: 'a', replacements: { retired: 'b' } })
    await w.setProps({ selected: ['a'] })
    expect(w.text()).toContain('отозвана')
    await w.get('[data-replace="retired"]').setValue('')
    expect(route.modelFallback?.replacements).toEqual({})
  })
})

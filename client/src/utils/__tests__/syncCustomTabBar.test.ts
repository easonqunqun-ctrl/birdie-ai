import Taro from '@/__mocks__/tarojs'
import { syncCustomTabBarRole, syncCustomTabBarSelected } from '@/utils/syncCustomTabBar'

const getCurrentInstance = Taro.getCurrentInstance as jest.Mock
const getTabBar = Taro.getTabBar as jest.Mock
const originalEnv = process.env.TARO_ENV

beforeEach(() => {
  process.env.TARO_ENV = 'weapp'
  getCurrentInstance.mockClear()
  getTabBar.mockReset()
})

afterEach(() => {
  if (originalEnv === undefined) Reflect.deleteProperty(process.env, 'TARO_ENV')
  else process.env.TARO_ENV = originalEnv
})

test('用当前页面获取自定义 TabBar，同步选中项和教练身份', () => {
  const page = { onLoad: jest.fn(), onUnload: jest.fn() }
  const bar = { setSelected: jest.fn(), setRole: jest.fn() }
  getCurrentInstance.mockReturnValueOnce({ page }).mockReturnValueOnce({ page })
  getTabBar.mockReturnValue(bar)

  syncCustomTabBarSelected(2)
  expect(syncCustomTabBarRole('coach')).toBe(true)
  expect(getTabBar).toHaveBeenCalledTimes(2)
  expect(getTabBar.mock.calls[0][0]).toBe(page)
  expect(getTabBar.mock.calls[1][0]).toBe(page)
  expect(bar.setSelected).toHaveBeenCalledWith(2)
  expect(bar.setRole).toHaveBeenCalledWith('coach')
})

test('页面或自定义组件未挂载时允许回退', () => {
  getCurrentInstance.mockReturnValueOnce({ page: null })
  expect(syncCustomTabBarRole('user')).toBe(false)
  expect(getTabBar).not.toHaveBeenCalled()
  expect(syncCustomTabBarRole('user')).toBe(false)
  getTabBar.mockReturnValue({})
  expect(syncCustomTabBarRole('coach')).toBe(false)
  expect(() => syncCustomTabBarSelected(0)).not.toThrow()
})

test('原生组件查询抛错时不阻断身份切换', () => {
  getTabBar.mockImplementationOnce(() => { throw new Error('page unloaded') })
  expect(syncCustomTabBarRole('user')).toBe(false)
})

test('非微信环境跳过自定义 TabBar 查询', () => {
  process.env.TARO_ENV = 'h5'
  syncCustomTabBarSelected(1)
  expect(syncCustomTabBarRole('coach')).toBe(false)
  expect(getCurrentInstance).not.toHaveBeenCalled()
  expect(getTabBar).not.toHaveBeenCalled()
})

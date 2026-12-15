// 没保存过语言选择时界面跟随浏览器语言，而 jsdom 的浏览器语言是 en-US。
// 用例里的断言按中文界面写，所以把测试环境固定成中文浏览器；要测别的语言的用例自己 spyOn 这个属性。
Object.defineProperty(navigator, 'languages', { configurable: true, get: () => ['zh-CN', 'zh'] })

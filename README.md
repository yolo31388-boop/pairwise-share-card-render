# pairwise-share-card-render

## 领域

应用开发

## 主题

分享卡片合成与资源就绪

## 说明

文本按折行布局、资源按就绪等待、尺寸按平台规格。

## 目录

- `mobile/__init__.py`
- `mobile/sharecard.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_sharecard.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

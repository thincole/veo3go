# Aiohttp Session Fix Guide

## Vấn đề
Lỗi "Unclosed client session" và "Unclosed connector" xảy ra khi aiohttp ClientSession không được đóng đúng cách.

## Nguyên nhân
1. **Session không được đóng:** Khi AiohttpDownloadManager bị destroy mà không gọi `stop()`
2. **Event loop cleanup không đúng:** Thread và event loop không được dừng đúng cách
3. **Connector không được đóng:** TCPConnector vẫn giữ connections mở

## Giải pháp đã áp dụng

### 1. **Cải thiện method `stop()`:**
```python
def stop(self):
    """Dừng download manager"""
    self.should_stop = True
    
    # Cancel download task
    if self.download_task and not self.download_task.done():
        self.download_task.cancel()
    
    # Đóng session an toàn
    if self.session and not self.session.closed:
        try:
            if self.event_loop and not self.event_loop.is_closed():
                close_task = asyncio.run_coroutine_threadsafe(self._close_session(), self.event_loop)
                close_task.result(timeout=5)
            else:
                asyncio.run(self._close_session())
        except Exception as e:
            logger.warning(f"⚠️ Error closing session: {e}")
    
    # Dừng event loop
    if self.event_loop and self.event_loop.is_running():
        self.event_loop.call_soon_threadsafe(self.event_loop.stop)
    
    # Đợi thread kết thúc
    if hasattr(self, 'thread') and self.thread.is_alive():
        self.thread.join(timeout=5)
    
    self.is_running = False
```

### 2. **Cải thiện method `_close_session()`:**
```python
async def _close_session(self):
    """Đóng session một cách an toàn"""
    try:
        if self.session and not self.session.closed:
            # Đóng tất cả pending requests
            await self.session.close()
            
            # Đóng connector
            if hasattr(self.session, 'connector') and self.session.connector:
                await self.session.connector.close()
            
            logger.info("✅ Session and connector closed successfully")
    except Exception as e:
        logger.warning(f"⚠️ Error in _close_session: {e}")
    finally:
        self.session = None
```

### 3. **Thêm destructor `__del__()`:**
```python
def __del__(self):
    """Destructor để đảm bảo cleanup"""
    try:
        if self.is_running:
            self.stop()
    except Exception as e:
        logger.warning(f"⚠️ Error in destructor: {e}")
```

### 4. **Cải thiện connector configuration:**
```python
connector = aiohttp.TCPConnector(
    limit=50,  # Giảm total connection pool size
    limit_per_host=10,  # Per-host connection limit
    ttl_dns_cache=300,  # DNS cache TTL
    use_dns_cache=True,
    keepalive_timeout=30,
    enable_cleanup_closed=True,
    force_close=True  # Force close connections
)
```

## Cách sử dụng đúng

### ✅ **Đúng cách:**
```python
# Tạo download manager
dm = AiohttpDownloadManager(max_concurrent_downloads=5)

try:
    # Sử dụng
    dm.add_download_task(task_id, video_url, output_path, prompt, counter)
    
    # Đợi hoàn thành
    time.sleep(10)
    
finally:
    # Luôn cleanup
    dm.stop()
    dm.cleanup()
```

### ❌ **Sai cách:**
```python
# Tạo và không cleanup
dm = AiohttpDownloadManager(max_concurrent_downloads=5)
dm.add_download_task(task_id, video_url, output_path, prompt, counter)
# Không gọi stop() và cleanup() -> Lỗi unclosed session
```

## Test để verify fix

Chạy test script:
```bash
cd 1.video-veo3/components
python test_download_manager_fix.py
```

Test sẽ:
1. Tạo và destroy download manager nhiều lần
2. Test context manager pattern
3. Test multiple managers cùng lúc
4. Verify không có lỗi "Unclosed client session"

## Kết quả mong đợi

**Trước khi fix:**
```
asyncio - ERROR - Unclosed client session
asyncio - ERROR - Unclosed connector
```

**Sau khi fix:**
```
✅ Session and connector closed successfully
✅ AiohttpDownloadManager stopped
```

## Best Practices

1. **Luôn gọi `stop()` và `cleanup()`** khi không cần dùng nữa
2. **Sử dụng try/finally** để đảm bảo cleanup
3. **Không tạo quá nhiều managers** cùng lúc
4. **Monitor logs** để phát hiện lỗi sớm
5. **Test cleanup** trong development

## Monitoring

Để monitor lỗi unclosed session:
```python
import warnings
warnings.filterwarnings("error", message=".*unclosed.*")
```

Hoặc check logs:
```bash
grep -i "unclosed" logs/*.log
```

## Kết luận

Fix này đảm bảo:
- ✅ Session được đóng đúng cách
- ✅ Connector được cleanup
- ✅ Event loop được dừng
- ✅ Thread được join
- ✅ Không có memory leaks
- ✅ Không có unclosed session warnings


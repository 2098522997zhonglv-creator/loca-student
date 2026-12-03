from django.apps import AppConfig
import logging

logger = logging.getLogger(__name__)


class KnowledgeConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'knowledge'
    verbose_name = '知识库管理'

    def ready(self):
        """应用启动时的初始化"""
        import sys
        from django.db import connection
        from django.db.utils import OperationalError
        
        # 注册信号处理器
        import knowledge.signals  # noqa

        # 只有常驻服务预热嵌入客户端。migrate 会另起短命进程，不能在里面探活。
        argv = " ".join(sys.argv)
        serverish = any(token in argv for token in ("runserver", "daphne", "uvicorn"))
        if serverish and "migrate" not in sys.argv:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1 FROM knowledge_knowledgebase LIMIT 1;")
                import threading
                thread = threading.Thread(target=self.warmup_embeddings, daemon=True)
                thread.start()
            except OperationalError:
                logger.info("数据库或表不存在，跳过嵌入客户端预热。")

    def warmup_embeddings(self):
        """进程内只构造一次 Ollama/OpenAI 嵌入客户端并探活。"""
        try:
            import time

            time.sleep(2)
            from .services import VectorStoreManager

            manager = VectorStoreManager.__new__(VectorStoreManager)
            manager.global_config = VectorStoreManager._get_global_config()
            manager._get_embeddings_instance()
            logger.info("嵌入客户端已在进程内预热，后续请求复用同一实例")
        except Exception as e:
            logger.warning(f"嵌入客户端预热失败: {e}")

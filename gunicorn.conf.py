import logging

from gunicorn.glogging import Logger

accesslog = "-"
access_log_format = '%({cf-connecting-ip}i)s %(h)s "%(r)s" %(s)s %(b)s %(M)sms "%(a)s"'


class _SkipHealth(logging.Filter):
    def filter(self, record):
        return "/api/health" not in record.getMessage()


class QuietHealthLogger(Logger):
    def setup(self, cfg):
        super().setup(cfg)
        self.access_log.addFilter(_SkipHealth())


logger_class = QuietHealthLogger

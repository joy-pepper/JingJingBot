"""真实 sqlite-vec + 确定性向量验证索引一致性；不联网、不加载真实模型。"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock

from config import ConfigError
from world.memory import Memory
from world.memory_vectors import VectorMemory, merge_hits
from world.vector_config import DEFAULTS, load


class FakeEmbedding:
    def __init__(self):
        self.calls = 0
        self.failure = None
        self.entered, self.release = threading.Event(), threading.Event()
        self.block = False

    def encode(self, texts, *, query=False):
        self.calls += 1
        if self.block:
            self.entered.set()
            self.release.wait(2)
        if self.failure:
            raise self.failure
        result = []
        for text in texts:
            if any(w in text for w in ('追问', '每次还问', '问题很多')):
                result.append([1., 0., 0.])
            elif '咖啡' in text:
                result.append([0., 1., 0.])
            else:
                result.append([0., 0., 1.])
        return result


class VectorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mem = Memory(self.root/'brain')
        self.addCleanup(self.mem.close)
        self.settings = dict(DEFAULTS, dimensions=3, batch_size=2, poll_seconds=60, min_similarity=.8)
        self.fake = FakeEmbedding()
        self.service = VectorMemory(self.mem, self.settings, self.fake)
        self.mem.vectors = self.service
        self.addAsyncCleanup(self.service.close)

    def add(self, text, *, people=(), private=False, dt=None):
        self.mem.add_long([dict(text=text, people=list(people), sensitivity='private' if private else 'public')], dt=dt)
        return next(r for r in self.mem.long_store.active(1000) if r['text'] == text)

    async def ready(self):
        # 测试显式控制索引批次，避免后台轮询与断言竞态。
        from concurrent.futures import ThreadPoolExecutor
        self.service.running = True
        self.service.executor = ThreadPoolExecutor(max_workers=1)
        while await self.service._work(self.service._batch):
            pass

    async def test_semantic_recall_finds_different_wording_and_respects_result_limit(self):
        row = self.add('爸爸不喜欢被连续追问', people=['dad'])
        self.add('午后会喝咖啡')
        self.assertEqual(self.mem.recall('你怎么每次还问'), [])
        await self.ready()
        self.assertEqual([r['id'] for r in await self.mem.recall_async('你怎么每次还问', limit=1)], [row['id']])
        self.assertEqual(await self.mem.recall_async(''), [])

    async def test_runtime_background_service_backfills_and_closes_cleanly(self):
        row = self.add('爸爸不喜欢被连续追问')
        self.mem.start_search()
        async def indexed():
            while True:
                hits = await self.mem.recall_async('你怎么每次还问')
                if hits:
                    return hits
                await asyncio.sleep(.01)
        hits = await asyncio.wait_for(indexed(), 2)
        self.assertEqual(hits[0]['id'], row['id'])
        await self.mem.close_search()
        self.assertFalse(self.service.running)
        self.assertIsNone(self.service.task)

    async def test_update_is_invisible_until_reindexed_and_always_returns_current_body(self):
        row = self.add('爸爸不喜欢被连续追问')
        await self.ready()
        source = dict(ref='change:1', kind='manual', text='现在明确喜欢咖啡', people=[], sensitivity='public', observed_at='2030-01-01T00:00:00+00:00')
        self.mem.apply_long_changes([dict(op='update', id=row['id'], version=row['version'], text='现在明确喜欢咖啡', sources=['S1'], reason='更新事实')], 'change', {'S1':source}, [row])
        self.assertEqual(await self.service.search('追问'), [])
        await self.service._work(self.service._batch)
        hits = await self.service.search('咖啡')
        self.assertEqual(hits[0]['version'], 2)
        self.assertEqual(hits[0]['text'], '现在明确喜欢咖啡')

    async def test_archive_is_excluded_from_current_candidates_but_available_as_history(self):
        row = self.add('爸爸不喜欢被连续追问')
        await self.ready()
        source = dict(ref='archive:1', kind='manual', text='明确撤销这个约定', people=[], sensitivity='public', observed_at='2030-01-01T00:00:00+00:00')
        self.mem.apply_long_changes([dict(op='archive', id=row['id'], version=1, sources=['S1'], reason='约定已撤销')], 'archive', {'S1':source}, [row])
        self.assertEqual(await self.service.search('追问'), [])
        await self.service._work(self.service._batch)
        self.assertEqual(await self.service.search('追问'), [])
        hits = await self.mem.recall_async('你怎么每次还问')
        self.assertEqual(hits[0]['status'], 'archived')
        self.assertIn('撤销', hits[0]['archive_reason'])

    async def test_metadata_filters_are_applied_before_top_k(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for i in range(5):
            self.add('私密追问约定%s' % i, people=['other'], private=True, dt=now)
        row = self.add('爸爸不喜欢被连续追问', people=['dad'], dt=now+timedelta(days=2))
        await self.ready()
        hits = await self.service.search('你怎么每次还问', limit=1, public_only=True, people=['dad'],
                                         start='2026-01-02T00:00:00+00:00', end='2026-01-04T00:00:00+00:00')
        self.assertEqual([r['id'] for r in hits], [row['id']])
        self.assertEqual(await self.service.search('你怎么每次还问', people=['absent']), [])
        self.assertEqual(await self.mem.recall_async('追问', people=['dad'], public_only=True), [row])

    async def test_keyword_privacy_filter_also_precedes_limit_when_vector_service_off(self):
        self.service.running = False
        for i in range(30):
            self.add('私密关键字记录%s' % i, private=True)
        public = self.add('公开关键字记录')
        self.assertEqual(await self.mem.recall_async('关键字', limit=1, public_only=True), [public])

    async def test_failed_embeddings_preserve_keyword_search_and_original_database(self):
        row = self.add('爸爸不喜欢被连续追问')
        await self.ready()
        self.fake.failure = RuntimeError('simulated')
        before = self.mem.long_store.stats()
        with self.assertLogs('world.memory.vectors', level='WARNING'):
            hits = await self.mem.recall_async('追问')
        self.assertEqual([r['id'] for r in hits], [row['id']])
        self.assertEqual(self.mem.long_store.stats(), before)

    async def test_keyword_fallback_rereads_version_changed_during_vector_wait(self):
        row = self.add('爸爸不喜欢被连续追问')
        await self.ready()
        async def change_while_waiting(*args, **kwargs):
            source = dict(ref='concurrent:1', kind='manual', text='同类事实现在有新说法', people=[],
                          sensitivity='public', observed_at='2030-01-01T00:00:00+00:00')
            self.mem.apply_long_changes([dict(op='update', id=row['id'], version=1, text='对于追问，现在的明确答复已更新', sources=['S1'], reason='新事实')],
                                       'concurrent', {'S1':source}, [row])
            return []
        self.service.search = AsyncMock(side_effect=change_while_waiting)
        hits = await self.mem.recall_async('追问')
        self.assertEqual(hits[0]['version'], 2)
        self.assertIn('明确答复已更新', hits[0]['text'])

    async def test_timeout_does_not_queue_more_work_and_close_waits_for_worker(self):
        self.add('爸爸不喜欢被连续追问')
        await self.ready()
        self.service.settings['query_timeout_seconds'] = .03
        self.fake.block = True
        with self.assertLogs('world.memory.vectors', level='WARNING'):
            self.assertEqual(await self.service.search('追问'), [])
        calls = self.fake.calls
        self.assertEqual(await self.service.search('追问'), [])
        self.assertEqual(self.fake.calls, calls)
        self.fake.release.set()
        await self.service.close()
        self.assertIsNone(self.service.executor)

    async def test_model_switch_never_uses_vectors_from_other_embedding_space(self):
        self.add('爸爸不喜欢被连续追问')
        await self.ready()
        self.service.model_key = 'different-model-space'
        self.assertEqual(await self.service.search('追问'), [])
        await self.service._work(self.service._batch)
        self.assertTrue(await self.service.search('追问'))

    async def test_auxiliary_database_can_be_removed_and_rebuilt_without_changing_memory(self):
        row = self.add('爸爸不喜欢被连续追问')
        await self.ready()
        await self.service.close()
        self.service.path.unlink()
        await self.ready()
        self.assertEqual((await self.service.search('追问'))[0]['id'], row['id'])
        self.assertEqual(len(self.mem.long_store.history(row['id'])), 1)

    async def test_sqlite_index_cannot_write_original_memory(self):
        self.add('爸爸不喜欢被连续追问')
        await self.ready()
        def attempt():
            with self.assertRaises(Exception):
                self.service.db.execute("DELETE FROM original.memories")
        await self.service._work(attempt)
        self.assertEqual(self.mem.long_store.stats()['active'], 1)

    async def test_candidates_and_review_use_semantic_results_without_changing_review_rotation(self):
        row = self.add('爸爸不喜欢被连续追问')
        other = self.add('对问题很多会感到不耐烦')
        self.add('午后会喝咖啡')
        await self.ready()
        self.assertIn(row['id'], [r['id'] for r in await self.mem.long_candidates_async([{'text':'你怎么每次还问'}])])
        before = self.mem.long_store.maintenance('2026-12-05', 1)
        references = await self.mem.review_references_async([row], 2)
        self.assertNotIn(row['id'], [r['id'] for r in references])
        self.assertIn(other['id'], [r['id'] for r in references])
        self.assertEqual(before, self.mem.long_store.maintenance('2026-12-05', 1))

    async def test_wrong_dimensions_nan_and_zero_vectors_are_rejected_without_partial_index(self):
        self.add('爸爸不喜欢被连续追问')
        from concurrent.futures import ThreadPoolExecutor
        self.service.running = True
        self.service.executor = ThreadPoolExecutor(max_workers=1)
        with self.assertLogs('world.memory.vectors', level='WARNING'):
            for values in ([1.,0.], [float('nan'),0.,1.], [0.,0.,0.]):
                self.fake.encode = lambda texts, **kw: [values for _ in texts]
                self.assertIsNone(await self.service._work(self.service._batch))
        count = await self.service._work(lambda: self.service.db.execute('SELECT count(*) FROM vectors').fetchone()[0])
        self.assertEqual(count, 0)

    def test_configuration_and_rank_fusion_are_bounded_and_do_not_duplicate(self):
        row = dict(id='a', text='正文')
        self.assertEqual(merge_hits([row], [row], 1, DEFAULTS), [row])
        for changes in ({'enabled':'yes'}, {'dimensions':True}, {'min_similarity':float('nan')}, {'unknown':1}):
            path = self.root/'config.json'
            path.write_text(json.dumps(dict(DEFAULTS, **changes)), encoding='utf-8')
            with self.assertRaises(ConfigError):
                load(path)


if __name__ == '__main__':
    unittest.main()

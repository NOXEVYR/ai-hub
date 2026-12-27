"""Cooperative checks use synthetic rows/fake transport, never real model networks."""
import copy
import io
import json
import threading
import time
import unittest
import urllib.error
from unittest import mock

from aihub import jobs, service_control, updater


class RecordingDB:
    def __init__(self):
        self.writes = []

    def upsert_model(self, row):
        self.writes.append(copy.deepcopy(row))


class Response(io.BytesIO):
    def read1(self, size=-1):
        return self.read(size)


def model(index=1, url='https://huggingface.co/fixture/model'):
    return {'path': f'C:/synthetic-fixture/{index}.safetensors',
            'filename': f'{index}.safetensors', 'source_url': url, 'mtime': 0}


class CooperativeControlTests(unittest.TestCase):
    def test_cancel_interrupts_request_interval_without_sleeping_full_interval(self):
        control = updater.CheckControl()
        waiting = threading.Event()
        result = []

        def run():
            waiting.set()
            try:
                control.wait(600)
            except updater.CheckStopped as error:
                result.append(error.reason)

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(waiting.wait(1))
        control.cancel()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, ['cancelled'])

    def test_monotonic_deadline_prevents_next_write(self):
        now = [0.0]
        control = updater.CheckControl(budget_seconds=10, clock=lambda: now[0])
        written = []
        control.write(written.append, 'before')
        now[0] = 10.0
        with self.assertRaises(updater.CheckStopped) as raised:
            control.write(written.append, 'after')
        self.assertEqual(raised.exception.reason, 'deadline')
        self.assertEqual(written, ['before'])

    def test_write_in_progress_completes_before_cancel_returns_no_new_write(self):
        control = updater.CheckControl()
        writing, release, cancel_finished = (threading.Event() for _ in range(3))
        written = []

        def write():
            writing.set()
            self.assertTrue(release.wait(2))
            written.append('already-admitted')

        worker = threading.Thread(target=lambda: control.write(write))
        worker.start()
        self.assertTrue(writing.wait(1))
        canceller = threading.Thread(target=lambda: (control.cancel(), cancel_finished.set()))
        canceller.start()
        self.assertFalse(cancel_finished.wait(0.05))
        release.set()
        worker.join(1)
        canceller.join(1)
        self.assertFalse(worker.is_alive())
        self.assertFalse(canceller.is_alive())
        self.assertTrue(cancel_finished.is_set())
        with self.assertRaises(updater.CheckStopped):
            control.write(written.append, 'too-late')
        self.assertEqual(written, ['already-admitted'])


class CheckerCancellationTests(unittest.TestCase):
    def setUp(self):
        self.db = RecordingDB()
        self.control = updater.CheckControl()
        self.cfg = {'network': {'request_interval': 0.0001}}
        self.messages = []
        self.checker = updater.Checker(self.db, self.cfg, self.messages.append, self.control)

    def test_unknown_rows_are_not_request_failures_and_progress_separates_them(self):
        rows = [model(i, 'https://example.invalid/manual') for i in range(12)]
        with mock.patch.object(self.checker, '_get_json') as request:
            result = self.checker.check_many(rows)
        request.assert_not_called()
        self.assertEqual(result['unknown'], 12)
        self.assertEqual(result['error'], 0)
        self.assertEqual(self.checker.consecutive_request_failures, 0)
        self.assertIn('请求或检查失败 0', self.messages[-1])
        self.assertIn('无法判断 12', self.messages[-1])

    def test_five_real_failed_requests_stop_without_writing_unfinished_fifth(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError('private proxy detail must not leak')
        with mock.patch.object(self.checker, '_opener', return_value=opener):
            with self.assertRaises(updater.CheckStopped) as raised:
                self.checker.check_many([model(i) for i in range(20)])
        self.assertEqual(raised.exception.reason, 'network_failures')
        self.assertEqual(opener.open.call_count, 5)
        self.assertEqual(len(self.db.writes), 4)
        self.assertTrue(all(row['update_state'] == 'error' for row in self.db.writes))
        self.assertNotIn('private proxy', json.dumps(self.db.writes))

    def test_source_search_request_failure_is_error_not_unknown(self):
        self.checker.net['civitai_base'] = 'https://civitai.com'
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError('fixture')
        missing = model()
        missing.update(source_url=None, filename='fixture-style.safetensors')
        with mock.patch.object(self.checker, '_opener', return_value=opener), \
                mock.patch.object(updater, '_sidecar_paths', return_value=[]), \
                mock.patch.object(updater, '_load_registry', return_value={}):
            result = self.checker.check_one(missing)
        self.assertEqual(result['state'], 'error')
        self.assertEqual(self.db.writes[-1]['update_state'], 'error')
        self.assertEqual(self.checker.consecutive_request_failures, 1)

    def test_successful_request_resets_streak_unknown_without_request_does_not(self):
        opener = mock.Mock()
        opener.open.side_effect = [urllib.error.URLError('fixture'), Response(b'{}')]
        with mock.patch.object(self.checker, '_opener', return_value=opener):
            with self.assertRaises(updater.UpdateRequestError):
                self.checker._get_json('https://example.invalid/fixture')
            self.checker.check_one(model(url='https://example.invalid/manual'))
            self.assertEqual(self.checker.consecutive_request_failures, 1)
            self.checker._get_json('https://example.invalid/fixture')
        self.assertEqual(self.checker.consecutive_request_failures, 0)

    def test_cancel_is_not_swallowed_by_search_or_model_error_handlers(self):
        self.control.cancel()
        for url in ('https://huggingface.co/fixture/model',
                    'https://civitai.com/models/1', None):
            with self.subTest(url=url), self.assertRaises(updater.CheckStopped) as raised:
                self.checker.check_many([model(url=url)])
            self.assertEqual(raised.exception.reason, 'cancelled')
        self.assertEqual(self.db.writes, [])

    def test_cancel_after_request_return_prevents_result_write(self):
        def response(*args, **kwargs):
            self.control.cancel()
            return {}

        with mock.patch.object(self.checker, '_get_json', side_effect=response):
            with self.assertRaises(updater.CheckStopped) as raised:
                self.checker.check_one(model())
        self.assertEqual(raised.exception.reason, 'cancelled')
        self.assertEqual(self.db.writes, [])

    def test_cancel_keeps_completed_model_and_does_not_start_next(self):
        rows = [model(1), model(2)]

        def completed(message):
            self.control.cancel()

        self.checker.progress_cb = completed
        with mock.patch.object(self.checker, '_get_json', return_value={}) as request:
            with self.assertRaises(updater.CheckStopped):
                self.checker.check_many(rows)
        self.assertEqual(request.call_count, 1)
        self.assertEqual([row['path'] for row in self.db.writes], [rows[0]['path']])

    def test_response_budget_and_close_are_enforced_without_large_allocation(self):
        response = Response(b'{' + b' ' * 32 + b'}')
        opener = mock.Mock(open=mock.Mock(return_value=response))
        with mock.patch.object(updater, 'MAX_RESPONSE_BYTES', 16), \
                mock.patch.object(self.checker, '_opener', return_value=opener):
            with self.assertRaises(updater.UpdateRequestError):
                self.checker._get_json('https://example.invalid/fixture')
        self.assertTrue(response.closed)
        self.assertEqual(self.db.writes, [])

    def test_deadline_after_network_return_closes_response_and_never_writes(self):
        now = [0.0]
        control = updater.CheckControl(budget_seconds=10, clock=lambda: now[0])
        checker = updater.Checker(self.db, self.cfg, control=control)
        response = Response(b'{}')

        def opened(*args, **kwargs):
            self.assertLessEqual(kwargs['timeout'], 10)
            now[0] = 11
            return response

        with mock.patch.object(checker, '_opener', return_value=mock.Mock(open=opened)):
            with self.assertRaises(updater.CheckStopped) as raised:
                checker.check_one(model())
        self.assertEqual(raised.exception.reason, 'deadline')
        self.assertTrue(response.closed)
        self.assertEqual(self.db.writes, [])

    def test_slow_chunk_stream_has_per_request_elapsed_guard(self):
        now = [0.0]
        control = updater.CheckControl(clock=lambda: now[0])
        checker = updater.Checker(self.db, self.cfg, control=control)

        class SlowResponse(Response):
            def read1(self, size=-1):
                now[0] += 11
                return self.read(1)

        response = SlowResponse(b'{}')
        with mock.patch.object(checker, '_opener', return_value=mock.Mock(open=mock.Mock(return_value=response))):
            with self.assertRaises(updater.UpdateRequestError):
                checker._get_json('https://example.invalid/fixture')
        self.assertEqual(now[0], 22)
        self.assertTrue(response.closed)
        self.assertEqual(self.db.writes, [])

    def test_cancel_during_source_search_propagates_instead_of_unknown(self):
        self.checker.net['civitai_base'] = 'https://civitai.com'
        missing = model(url=None)
        missing['filename'] = 'fixture-style.safetensors'
        with mock.patch.object(updater, '_sidecar_paths', return_value=[]), \
                mock.patch.object(updater, '_load_registry', return_value={}), \
                mock.patch.object(self.checker, '_get_json', side_effect=updater.CheckStopped('cancelled')):
            with self.assertRaises(updater.CheckStopped):
                self.checker.check_one(missing)
        self.assertEqual(self.db.writes, [])

    def test_cli_batch_without_explicit_control_uses_bounded_check(self):
        checker = updater.Checker(self.db, self.cfg)
        with mock.patch.object(checker, 'check_one', return_value={'state': 'unknown'}):
            checker.check_many([model()])
        self.assertIsInstance(checker.control, updater.CheckControl)


class JobCancellationTests(unittest.TestCase):
    def setUp(self):
        self.gate = service_control.ActivityGate()
        self.patches = [mock.patch.object(service_control, 'GATE', self.gate),
                        mock.patch.object(jobs, '_jobs', {})]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def wait_finished(self, job):
        deadline = time.monotonic() + 2
        while job['finished'] is None and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertIsNotNone(job['finished'])
        return job

    def test_inflight_request_keeps_gate_until_worker_observes_cancel(self):
        control = updater.CheckControl()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        db = RecordingDB()
        checker = updater.Checker(db, {'network': {}}, control=control)

        def request(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise RuntimeError('fixture release missing')
            return {}

        def target():
            with mock.patch.object(checker, '_get_json', side_effect=request):
                checker.check_many([model()])

        target._job_control = control
        job = jobs.start('check-updates', target)
        self.assertTrue(entered.wait(1))
        first = jobs.request_cancel('check-updates', job['job_id'])
        self.assertTrue(first['accepted'])
        self.assertEqual(first['job']['status'], 'running')
        self.assertTrue(first['job']['cancel_requested'])
        self.assertFalse(self.gate.request_stop())
        self.assertEqual(jobs.request_cancel('check-updates', job['job_id'])['reason'], 'already_requested')
        release.set()
        self.wait_finished(job)
        self.assertEqual(job['status'], 'cancelled')
        self.assertEqual(job['stop_reason'], 'cancelled')
        self.assertEqual(db.writes, [])
        self.assertTrue(self.gate.request_stop())

    def test_stale_job_id_cannot_cancel_replacement(self):
        old = jobs.start('check-updates', lambda: None)
        self.wait_finished(old)
        control = updater.CheckControl()
        release, entered = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def target():
            entered.set()
            release.wait(2)
            control.checkpoint()

        target._job_control = control
        current = jobs.start('check-updates', target)
        self.assertTrue(entered.wait(1))
        self.assertNotEqual(current['job_id'], old['job_id'])
        self.assertEqual(jobs.request_cancel('check-updates', old['job_id'])['reason'], 'job_changed')
        self.assertFalse(control.event.is_set())
        release.set()
        self.wait_finished(current)
        self.assertEqual(current['status'], 'done')

    def test_non_cancellable_job_cannot_be_signalled(self):
        release = threading.Event()
        self.addCleanup(release.set)
        job = jobs.start('scan', lambda: release.wait(2))
        result = jobs.request_cancel('scan', job['job_id'])
        self.assertEqual(result['reason'], 'not_cancellable')
        self.assertFalse(self.gate.request_stop())
        release.set()
        self.wait_finished(job)

    def test_job_snapshots_are_detached_and_hide_control_object(self):
        control = updater.CheckControl()
        release = threading.Event()
        self.addCleanup(release.set)

        def target():
            release.wait(2)

        target._job_control = control
        job = jobs.start('check-updates', target)
        public = jobs.get_jobs()[0]
        self.assertNotIn('_control', public)
        json.dumps(public)
        public['status'] = 'done'
        self.assertTrue(jobs.running('check-updates'))
        release.set()
        self.wait_finished(job)

    def test_deadline_and_request_failure_terminal_statuses_release_gate(self):
        for reason, status in [('deadline', 'timed_out'), ('network_failures', 'stopped')]:
            with self.subTest(reason=reason):
                def target():
                    raise updater.CheckStopped(reason)
                target._job_control = updater.CheckControl()
                job = jobs.start('check-updates', target)
                self.wait_finished(job)
                self.assertEqual(job['status'], status)
                self.assertEqual(job['stop_reason'], reason)
                self.assertIsNone(job['error'])
                self.assertFalse(job['cancellable'])
                self.assertEqual(self.gate._active, 0)


if __name__ == '__main__':
    unittest.main()

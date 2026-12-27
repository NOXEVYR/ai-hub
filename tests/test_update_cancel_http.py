"""Cancellation over real loopback HTTP, synthetic SQLite and no model network."""
import copy
import http.client
import json
import threading
import time
from unittest import mock

import server
from aihub import api, jobs, service_control, updater
from test_aihub import Fixture


class UpdateCancellationHTTP(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg.update(workspace_managed=True, network={'request_interval': 0.001})
        self.cfg_before = copy.deepcopy(self.cfg)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.gate = service_control.ActivityGate()
        self.patches = [mock.patch.object(server, 'DB_OBJ', self.db),
                        mock.patch.object(server, 'CFG', self.cfg),
                        mock.patch.object(service_control, 'GATE', self.gate),
                        mock.patch.object(jobs, '_jobs', {})]
        for patch in self.patches:
            patch.start()
        class QuietHandler(server.Handler):
            def log_message(self, *_args):
                pass
        self.httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
        self.port = self.httpd.server_address[1]
        self.control = service_control.ServiceControl(self.folder, self.folder / 'data',
                                                     self.port, self.gate)
        self.httpd.service_control = self.control
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.path = str(self.ai / 'synthetic.safetensors')
        self.db.upsert_model({'path': self.path, 'filename': 'synthetic.safetensors',
                              'mtype': 'LoRA', 'missing': 0, 'notes': 'keep notes',
                              'rating': 9, 'source_url': 'https://civitai.com/models/1',
                              'update_state': 'unchecked'})

    def tearDown(self):
        self.release.set()
        end = time.monotonic() + 3
        while jobs.running('check-updates') and time.monotonic() < end:
            time.sleep(.005)
        self.assertFalse(jobs.running('check-updates'))
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(2)
        for patch in reversed(self.patches):
            patch.stop()
        super().tearDown()

    def request(self, path, body=None, headers=None, method='POST'):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            connection.request(method, path,
                               body=json.dumps(body) if body is not None else None,
                               headers={'Content-Type': 'application/json', **(headers or {})})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def blocked_response(self, _checker, *_args, **_kwargs):
        self.entered.set()
        if not self.release.wait(3):
            raise AssertionError('synthetic request was not released')
        return {'modelVersions': [{'id': 7, 'name': 'fixture'}]}

    def start_check(self):
        status, value = self.request('/api/models/check-updates', {'scope': 'all'})
        self.assertEqual(status, 200, value)
        self.assertTrue(self.entered.wait(2))
        status, value = self.request('/api/jobs', method='GET')
        self.assertEqual(status, 200)
        return value['jobs'][0]

    def shutdown(self):
        return self.request('/api/desktop/shutdown',
                            {'instance_id': self.control.record['instance_id'],
                             'install_root': str(self.folder)},
                            {'X-AIHub-Control-Token': self.control.record['token']})

    def wait_finished(self):
        end = time.monotonic() + 2
        while jobs.running('check-updates') and time.monotonic() < end:
            time.sleep(.005)
        self.assertFalse(jobs.running('check-updates'))
        return jobs.get_jobs()[0]

    def test_cancel_is_request_then_worker_termination_then_normal_shutdown(self):
        with mock.patch.object(updater.Checker, '_get_json', self.blocked_response):
            job = self.start_check()
            self.assertTrue(job['cancellable'])
            self.assertEqual(self.shutdown()[0], 409)
            status, value = self.request('/api/models/check-updates/cancel', {'job_id': job['job_id']})
            self.assertEqual(status, 200, value)
            self.assertTrue(value['accepted'])
            self.assertTrue(value['cancel_requested'])
            self.assertEqual(value['status'], 'running')
            self.assertEqual(self.shutdown()[0], 409)
            self.assertFalse(self.gate.stopping)
            again = self.request('/api/models/check-updates/cancel', {'job_id': job['job_id']})
            self.assertEqual(again[1]['reason'], 'already_requested')
            self.release.set()
            terminal = self.wait_finished()
            self.assertEqual(terminal['status'], 'cancelled')
            self.assertEqual(terminal['stop_reason'], 'cancelled')
            row = self.db.model_by_path(self.path)
            self.assertEqual((row['notes'], row['rating'], row['update_state']),
                             ('keep notes', 9, 'unchecked'))
            self.assertIsNone(self.db.get_meta('update_check_at'))
            self.assertEqual(self.cfg, self.cfg_before)
            status, value = self.request('/api/models/check-updates/cancel', {'job_id': job['job_id']})
            self.assertEqual(status, 200)
            self.assertEqual(value['reason'], 'not_running')
            self.assertEqual(self.shutdown()[0], 202)
            self.thread.join(2)
            self.assertFalse(self.thread.is_alive())

    def test_bad_or_extra_parameters_cannot_cancel_active_job(self):
        with mock.patch.object(updater.Checker, '_get_json', self.blocked_response):
            job = self.start_check()
            for body in (None, [], {}, {'job_id': ''}, {'job_id': 123},
                         {'job_id': 'x' * 32}, {'job_id': job['job_id'], 'force': True}):
                with self.subTest(body=body):
                    status, value = self.request('/api/models/check-updates/cancel', body)
                    self.assertEqual(status, 400, value)
            self.assertFalse(jobs.get_jobs()[0]['cancel_requested'])
            self.release.set()
            self.assertEqual(self.wait_finished()['status'], 'done')

    def test_host_origin_method_and_wrong_job_cannot_cancel(self):
        with mock.patch.object(updater.Checker, '_get_json', self.blocked_response):
            job = self.start_check()
            for headers in ({'Host': 'evil.invalid'}, {'Origin': 'https://evil.invalid'}):
                status, _ = self.request('/api/models/check-updates/cancel',
                                         {'job_id': job['job_id']}, headers)
                self.assertEqual(status, 403)
            self.assertEqual(self.request('/api/models/check-updates/cancel', method='GET')[0], 404)
            status, value = self.request('/api/models/check-updates/cancel', {'job_id': '0' * 32})
            self.assertEqual(status, 409)
            self.assertEqual(value['code'], 'job_changed')
            self.assertFalse(jobs.get_jobs()[0]['cancel_requested'])
            self.release.set()
            self.wait_finished()

    def test_old_job_cancel_does_not_target_restarted_check(self):
        with mock.patch.object(updater.Checker, '_get_json', self.blocked_response):
            first = self.start_check()
            self.release.set()
            self.wait_finished()
            self.release.clear()
            self.entered.clear()
            second = self.start_check()
            self.assertNotEqual(first['job_id'], second['job_id'])
            status, value = self.request('/api/models/check-updates/cancel', {'job_id': first['job_id']})
            self.assertEqual(status, 409)
            self.assertFalse(value['accepted'])
            self.assertFalse(jobs.get_jobs()[0]['cancel_requested'])
            self.release.set()
            self.wait_finished()

import ast
import importlib.util
from itertools import permutations
import json
import re
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from crm_to_chat.consume import CUSTOMER_AVATAR_ROUTE, MESSAGE_STATUS_ROUTE, receive_with
from crm_to_chat.contracts import parse_customer_avatar_event, parse_event, parse_message_status_event, projection
from crm_to_chat.errors import ContractError
from crm_to_chat.writer import ChatWriter, row_values
from helpers import encoded, fixture


class Cursor:
    def __init__(self, connection): self.q = connection.cursor()
    def __enter__(self): return self
    def __exit__(self, *_): self.q.close()
    def execute(self, sql, values=()):
        sql = sql.replace(' FOR UPDATE', '').replace('%s', '?')
        if ' ON DUPLICATE KEY UPDATE ' in sql:
            key = 'msg_id' if 'INSERT INTO crm_contact_response ' in sql else 'conversation_id'
            sql = sql.replace(' ON DUPLICATE KEY UPDATE ', f' ON CONFLICT({key}) DO UPDATE SET ')
            sql = re.sub(r'VALUES\((\w+)\)', r'excluded.\1', sql)
        self.q.execute(sql, values)
    def fetchone(self):
        row = self.q.fetchone()
        return dict(row) if row else None


class Connection:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        values = row_values(parse_event(encoded(fixture())))
        columns = ','.join(f'{column} '+('INTEGER' if column in {'revision','workspace_id','role','deleted','crm_customer_id'} else 'TEXT') for column in values)
        self.db.executescript('CREATE TABLE crm_contact_response (id INTEGER PRIMARY KEY AUTOINCREMENT,'+columns+',labels TEXT DEFAULT "",UNIQUE(msg_id));'
            'CREATE TABLE crm_event_receipt(workspace_id TEXT,event_id TEXT,event_hash TEXT,PRIMARY KEY(workspace_id,event_id));'
            'CREATE TABLE crm_customer_avatar(workspace_id TEXT,customer_id TEXT,revision INTEGER,avatar_url TEXT,'
            'PRIMARY KEY(workspace_id,customer_id));'
            'CREATE TABLE crm_message_status(workspace_id TEXT,message_id TEXT,revision INTEGER,base_revision INTEGER,'
            'status TEXT,message_updated_at TEXT,PRIMARY KEY(workspace_id,message_id));'
            'CREATE TABLE chatwoot_conversation_update(conversation_id TEXT PRIMARY KEY,msg_count INT,table_id INT,last_role INT,'
            'last_contact_response_id INT,income_name TEXT,customer_avatar TEXT,outgo_name TEXT,contact_id TEXT,inbox_name TEXT,'
            'msg_source_type INT,msg_source_name TEXT,start_time TEXT,update_date TEXT,no_need_reply INT DEFAULT 0);')
    def cursor(self): return Cursor(self.db)
    def begin(self): self.db.execute('BEGIN')
    def commit(self): self.db.commit()
    def rollback(self): self.db.rollback()


def avatar_fixture(revision="1", url="https://example.test/avatar?token=current", workspace="1"):
    return {"schemaVersion": 1, "eventType": "customer.avatar.updated",
            "eventId": f"crm-msgsite-avatar:{workspace}:3001:{revision}", "workspaceId": workspace,
            "customerId": "3001", "revision": revision, "avatarUrl": url,
            "emittedAt": "2026-10-10T11:00:00Z"}


def status_fixture(revision="2", base="1", status="delivered", workspace="1"):
    return {"schemaVersion": 1, "eventType": "message.status.updated",
            "eventId": f"crm-msgsite-status:{workspace}:1001:{revision}", "workspaceId": workspace,
            "messageId": "1001", "revision": revision, "baseRevision": base, "status": status,
            "updatedAt": "2026-10-10T11:00:00Z", "emittedAt": "2026-10-10T11:00:01Z"}


class CutoverTests(unittest.TestCase):
    def test_customer_owns_timeline_and_channel_conversation_is_preserved(self):
        event = parse_event(encoded(fixture()))
        self.assertEqual(projection(event)['identity']['conversationKey'], 'crm_3001')
        self.assertEqual(row_values(event)['crm_conversation_id'], '2001')
        self.assertEqual(row_values(event)['conversation_id'], 'crm_3001')

    def test_unlinked_customer_does_not_create_wrong_jump(self):
        data = fixture(); data['message']['customerId'] = None
        event = parse_event(encoded(data))
        self.assertIsNone(projection(event)['crmUrl'])
        self.assertEqual(row_values(event)['conversation_id'], 'crm_unlinked_2001')

    def test_html_is_escaped_and_media_ids_not_expiring_urls(self):
        data = fixture(); data['message']['text'] = '<script>alert(1)</script>\nHello'
        values = row_values(parse_event(encoded(data)))
        self.assertNotIn('<script>', values['content'])
        self.assertIn('<br>', values['content'])
        self.assertEqual(json.loads(values['attachment'])[0]['data_url'], 'media:message/1001/0')

    def test_writer_duplicate_stale_conflict_and_manual_flag(self):
        c = Connection(); writer = ChatWriter(c)
        event = parse_event(encoded(fixture()))
        self.assertEqual(writer.apply(event), 'applied')
        self.assertEqual(writer.apply(event), 'duplicate')
        c.db.execute('UPDATE chatwoot_conversation_update SET no_need_reply=1'); c.commit()
        second = fixture(event_id='2', revision='2');second['message']['text']='Edited'
        self.assertEqual(writer.apply(parse_event(encoded(second))), 'applied')
        stale = fixture(event_id='late')
        self.assertEqual(writer.apply(parse_event(encoded(stale))), 'stale')
        conflict = fixture(event_id='conflict', revision='2')
        with self.assertRaises(ContractError): writer.apply(parse_event(encoded(conflict)))
        self.assertEqual(c.db.execute('SELECT COUNT(*) FROM crm_event_receipt WHERE event_id="conflict"').fetchone()[0], 0)
        row = c.db.execute('SELECT * FROM chatwoot_conversation_update').fetchone()
        self.assertEqual(row['msg_count'],1); self.assertEqual(row['no_need_reply'],1)

    def test_ownership_move_and_tombstone(self):
        c=Connection();writer=ChatWriter(c);writer.apply(parse_event(encoded(fixture())))
        move=fixture(event_id='move',revision='2');move['message']['customerId']='3002'
        writer.apply(parse_event(encoded(move)))
        self.assertEqual(c.db.execute('SELECT msg_count FROM chatwoot_conversation_update WHERE conversation_id="crm_3001"').fetchone()[0],0)
        deleted=fixture(event_id='delete',revision='3');deleted['message'].update(customerId='3002',deleted=True,text=None,attachments=[])
        writer.apply(parse_event(encoded(deleted)))
        self.assertEqual(c.db.execute('SELECT msg_count FROM chatwoot_conversation_update WHERE conversation_id="crm_3002"').fetchone()[0],0)
        self.assertEqual(c.db.execute('SELECT deleted FROM crm_contact_response').fetchone()[0],1)

    def test_avatar_updates_summary_without_rewriting_messages_and_survives_late_snapshots(self):
        c = Connection()
        writer = ChatWriter(c, customer_avatar_events=True)
        first = fixture()
        first['presentation'] = {'customerAvatar': 'old'}
        writer.apply(parse_event(encoded(first)))
        c.db.execute('UPDATE chatwoot_conversation_update SET no_need_reply=1')
        c.commit()
        before = dict(c.db.execute('SELECT * FROM crm_contact_response').fetchone())
        updated = avatar_fixture('2')
        event = parse_customer_avatar_event(encoded(updated))
        self.assertEqual(writer.apply(event), 'applied')
        self.assertEqual(writer.apply(event), 'duplicate')
        self.assertEqual(dict(c.db.execute('SELECT * FROM crm_contact_response').fetchone()), before)
        self.assertEqual(writer.apply(parse_customer_avatar_event(encoded(avatar_fixture()))), 'stale')
        modified = dict(updated, avatarUrl='different')
        with self.assertRaisesRegex(ContractError, 'event_id_conflict'):
            writer.apply(parse_customer_avatar_event(encoded(modified)))
        late = fixture(event_id='late-snapshot', revision='2')
        late['presentation'] = {'customerAvatar': 'old', 'customerName': 'Updated name'}
        writer.apply(parse_event(encoded(late)))
        row = c.db.execute('SELECT * FROM chatwoot_conversation_update').fetchone()
        self.assertEqual(row['customer_avatar'], updated['avatarUrl'])
        self.assertEqual(row['outgo_name'], 'Updated name')
        self.assertEqual(row['no_need_reply'], 1)

    def test_avatar_clear_before_first_snapshot_and_workspace_scope(self):
        c = Connection()
        writer = ChatWriter(c, customer_avatar_events=True)
        writer.apply(parse_customer_avatar_event(encoded(avatar_fixture(url=None))))
        self.assertEqual(c.db.execute('SELECT COUNT(*) FROM chatwoot_conversation_update').fetchone()[0], 0)
        first = fixture()
        first['presentation'] = {'customerAvatar': 'old'}
        writer.apply(parse_event(encoded(first)))
        writer.apply(parse_customer_avatar_event(encoded(avatar_fixture('2', workspace='2'))))
        self.assertEqual(c.db.execute('SELECT customer_avatar FROM chatwoot_conversation_update').fetchone()[0], '')

    def test_avatar_route_validates_workspace_and_acknowledges_after_commit(self):
        c = Connection()
        writer = ChatWriter(c, customer_avatar_events=True)
        channel = Mock()
        method = SimpleNamespace(routing_key=CUSTOMER_AVATAR_ROUTE, delivery_tag=12)
        receive = receive_with(writer, ('1',), 'primary', customer_avatar_events=True)
        channel.basic_ack.side_effect = lambda **_: self.assertEqual(
            c.db.execute('SELECT COUNT(*) FROM crm_customer_avatar').fetchone()[0], 1)
        receive(channel, method, None, encoded(avatar_fixture()))
        channel.basic_ack.assert_called_once_with(delivery_tag=12)
        receive(channel, method, None, encoded(avatar_fixture(workspace='2')))
        channel.basic_nack.assert_called_once_with(delivery_tag=12, requeue=False)

    def test_status_updates_converge_with_the_base_snapshot_in_any_delivery_order(self):
        snapshot = parse_event(encoded(fixture()))
        delivered = parse_message_status_event(encoded(status_fixture()))
        read = parse_message_status_event(encoded(status_fixture("3", status="read")))
        for order in permutations([snapshot, delivered, read]):
            with self.subTest(order=[event.revision for event in order]):
                c = Connection()
                writer = ChatWriter(c, message_status_events=True)
                for event in order:
                    writer.apply(event)
                latest = dict(c.db.execute('SELECT * FROM crm_contact_response').fetchone())
                self.assertEqual(json.loads(latest['content_attribute'])['crm']['status'], 'read')
                self.assertEqual(latest['update_date'], '2026-10-10 19:00:00')
                self.assertEqual(latest['revision'], snapshot.revision)
                self.assertEqual(latest['snapshot_hash'], snapshot.message_fingerprint)
                self.assertEqual(latest['content'], row_values(snapshot)['content'])
                self.assertEqual(latest['attachment'], row_values(snapshot)['attachment'])
                self.assertEqual(writer.apply(read), 'duplicate')
                c.db.close()

    def test_later_full_snapshot_supersedes_a_status_and_preserves_the_tombstone(self):
        c = Connection()
        writer = ChatWriter(c, message_status_events=True)
        writer.apply(parse_event(encoded(fixture())))
        pending = parse_message_status_event(encoded(status_fixture("4", base="3")))
        self.assertEqual(writer.apply(pending), 'deferred')
        replacement = fixture(event_id='replacement', revision='5')
        replacement['message'].update(deleted=True, text=None, attachments=[], status='sent')
        writer.apply(parse_event(encoded(replacement)))
        self.assertEqual(c.db.execute('SELECT COUNT(*) FROM crm_message_status').fetchone()[0], 0)
        self.assertEqual(c.db.execute('SELECT deleted FROM crm_contact_response').fetchone()[0], 1)
        self.assertEqual(writer.apply(parse_message_status_event(encoded(status_fixture()))), 'stale')
        self.assertEqual(writer.apply(pending), 'duplicate')

    def test_status_ack_waits_for_durable_deferred_state_and_rejects_another_workspace(self):
        c = Connection()
        writer = ChatWriter(c, message_status_events=True)
        channel = Mock()
        method = SimpleNamespace(routing_key=MESSAGE_STATUS_ROUTE, delivery_tag=12)
        receive = receive_with(writer, ('1', '2'), 'primary', message_status_events=True)
        channel.basic_ack.side_effect = lambda **_: self.assertFalse(c.db.in_transaction)
        receive(channel, method, None, encoded(status_fixture()))
        self.assertEqual(c.db.execute('SELECT COUNT(*) FROM crm_message_status').fetchone()[0], 1)
        self.assertEqual(c.db.execute('SELECT COUNT(*) FROM crm_contact_response').fetchone()[0], 0)
        writer.apply(parse_event(encoded(fixture())))
        receive(channel, method, None, encoded(status_fixture(workspace='2')))
        channel.basic_ack.assert_called_once_with(delivery_tag=12)
        channel.basic_nack.assert_called_once_with(delivery_tag=12, requeue=False)

    def test_status_event_requires_a_monotonic_base_and_uses_the_canonical_id(self):
        with self.assertRaisesRegex(ContractError, 'invalid_base_revision'):
            parse_message_status_event(encoded(status_fixture(base="2")))
        with self.assertRaisesRegex(ContractError, 'invalid_event_id'):
            parse_message_status_event(encoded(dict(status_fixture(), eventId='different')))

    def test_old_consumer_no_chat_db_calls_but_followup_and_forward_remain(self):
        path=Path(r'E:\PycharmProjects\respond_webhook\respond_to_msgsite\service\queue_handle.py')
        module=ast.parse(path.read_text(encoding='utf-8'))
        cls=next(node for node in module.body if isinstance(node,ast.ClassDef) and node.name=='QueueHandler')
        forbidden=Mock(); forbidden.get_id_by_msg_id.side_effect=AssertionError('chat_db accessed')
        context={'os':SimpleNamespace(getenv=lambda *args: 'false'), 'json':json,'logger':Mock(),
            'ContactResponseDAO':forbidden,'RespondConvMapDAO':forbidden,'MapConversationRespondDAO':forbidden,
            'AttachUploadHistoryDAO':forbidden,'ChatwootConversationUpdateDAO':forbidden,
            'FeishuFollowupSales':Mock(),'datetime':__import__('datetime').datetime}
        exec(compile(ast.Module(body=[cls],type_ignores=[]),str(path),'exec'),context)
        handler=context['QueueHandler']();handler._publish_forward_payload=Mock()
        handler.handle_data({'message_id':'9001','contact_id':'8001','event_type':'message.sent','content':'test #fw',
                             'channel_id':'7001','channel_name':'fixture','msg_time':'2026-10-12 10:00:00',
                             'attach_map_list':[{'msg_id':'9001'}]})
        self.assertEqual(forbidden.mock_calls,[])
        handler._publish_forward_payload.assert_called_once()
        handler.feishu_followup.process_message.assert_called_once()

    def test_display_links_require_canonical_or_verified_customer(self):
        path=Path(r'E:\PycharmProjects\chatwoot_message\service\crm_identity.py')
        spec=importlib.util.spec_from_file_location('identity_test',path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertIsNone(module.decorate({'conversation_id':'rd_3001','respond_conv_id':'3001'})['crm_url'])
        self.assertEqual(module.decorate({'conversation_id':'rd_9001'},'3001')['crm_url'],'https://crm.365d4u.com/inbox/3001')
        self.assertEqual(module.decorate({'conversation_id':'crm_3002'},'9999')['crm_customer_id'],'3002')

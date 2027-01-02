import re
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import get_organization
from crm.models import Activity, Comment, EmailVerification, Lead, Profile, Task
from crm.tasks import send_follow_up_reminders
from crm_project.celery import app as celery_app


def authenticate_test_client(client):
    user = User.objects.create_user(username='tester@example.com', email='tester@example.com', password='StrongPass123!')
    client.force_login(user)
    return user


def create_lead(owner, **kwargs):
    """Lead.objects.create() with the required owner/organization tenancy fields filled in."""
    return Lead.objects.create(owner=owner, organization=get_organization(owner), **kwargs)


class LoginPageTests(TestCase):
    def test_login_page_contains_email_and_password_fields(self):
        response = self.client.get(reverse('login'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="email"')
        self.assertContains(response, 'name="password"')
        self.assertContains(response, 'Prisijungti')


class DashboardPageTests(TestCase):
    def test_dashboard_shows_key_metrics_and_recent_activity(self):
        authenticate_test_client(self.client)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Šiandien susisiekti')
        self.assertContains(response, 'Nauji')
        self.assertContains(response, 'Pipeline')
        self.assertContains(response, 'Šiandienos užduotys')
        self.assertContains(response, 'Paskutinė veikla')


class AccessControlTests(TestCase):
    def test_anonymous_user_is_redirected_from_protected_pages(self):
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('next=', response.url)
        self.assertIn('/dashboard', response.url)


class LeadManagementTests(TestCase):
    def test_lead_list_page_shows_new_lead_button_and_filters(self):
        authenticate_test_client(self.client)
        response = self.client.get(reverse('lead-list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Pridėti leadą')
        self.assertContains(response, 'Paieška')
        self.assertContains(response, 'Statusas')

    def test_lead_creation_saves_a_new_lead(self):
        authenticate_test_client(self.client)
        response = self.client.post(
            reverse('lead-create'),
            {
                'name': 'Mantas',
                'company': 'Studio X',
                'email': 'mantas@example.com',
                'phone': '+37060000000',
                'status': 'new',
                'budget': '1500.00',
                'notes': 'Pirmas kontaktas',
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(Lead.objects.filter(name='Mantas').exists())

    def test_lead_detail_and_edit_delete_workflow(self):
        user = authenticate_test_client(self.client)
        lead = create_lead(user, name='Laura', company='Studio Y', status='proposal', budget='900.00')

        detail_response = self.client.get(reverse('lead-detail', args=[lead.pk]))
        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, 'Laura')

        edit_response = self.client.post(
            reverse('lead-edit', args=[lead.pk]),
            {'name': 'Laura', 'company': 'Studio Y', 'status': 'won', 'budget': '1200.00', 'notes': 'Updated'},
        )
        self.assertEqual(edit_response.status_code, 302)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'won')

        delete_response = self.client.post(reverse('lead-delete', args=[lead.pk]))
        self.assertEqual(delete_response.status_code, 302)
        self.assertFalse(Lead.objects.filter(pk=lead.pk).exists())

    def test_inline_status_update_and_comments_and_reminder(self):
        user = authenticate_test_client(self.client)
        lead = create_lead(user, name='Jonas', company='Studio Z', email='jonas@example.com', status='new', budget='600.00')

        status_response = self.client.post(
            reverse('lead-status-update', args=[lead.pk]),
            {'status': 'contacted'},
        )
        self.assertEqual(status_response.status_code, 302)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'contacted')

        comment_response = self.client.post(
            reverse('lead-comment-add', args=[lead.pk]),
            {'body': 'Vakar kalbėjomės su klientu.'},
        )
        self.assertEqual(comment_response.status_code, 302)
        self.assertTrue(Comment.objects.filter(lead=lead, body='Vakar kalbėjomės su klientu.').exists())

        reminder_response = self.client.post(reverse('lead-reminder-send', args=[lead.pk]))
        self.assertEqual(reminder_response.status_code, 302)

    def test_lead_detail_page_shows_actions_and_task_form(self):
        user = authenticate_test_client(self.client)
        lead = create_lead(user, name='Milda', company='Studio W', status='proposal', budget='900.00')

        response = self.client.get(reverse('lead-detail', args=[lead.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Redaguoti')
        self.assertContains(response, 'Nauja užduotis')
        self.assertContains(response, 'Laimėtas')
        self.assertContains(response, 'Komunikacija')

    def test_task_toggle_and_activity_log_and_quick_actions(self):
        user = authenticate_test_client(self.client)
        lead = create_lead(user, name='Eglė', company='Studio Q', status='new', budget='650.00')
        task = Task.objects.create(lead=lead, title='Paskambinti')

        toggle_response = self.client.post(reverse('task-toggle', args=[task.pk]))
        self.assertEqual(toggle_response.status_code, 302)
        task.refresh_from_db()
        self.assertTrue(task.completed)

        activity_response = self.client.post(
            reverse('lead-status-mark', args=[lead.pk, 'won']),
        )
        self.assertEqual(activity_response.status_code, 302)
        self.assertTrue(Activity.objects.filter(lead=lead, action='status_change').exists())

        quick_action_response = self.client.post(
            reverse('lead-quick-action', args=[lead.pk]),
            {'action': 'reminder'},
        )
        self.assertEqual(quick_action_response.status_code, 302)

    def test_registration_creates_a_user(self):
        response = self.client.post(
            reverse('register'),
            {
                'username': 'newuser@example.com',
                'email': 'newuser@example.com',
                'password1': 'StrongPass123!',
                'password2': 'StrongPass123!',
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(User.objects.filter(username='newuser@example.com').exists())

    def test_reminder_sends_an_email(self):
        user = authenticate_test_client(self.client)
        lead = create_lead(user, name='Tomas', company='Studio R', email='tomas@example.com', status='new', budget='400.00')

        with patch('crm.views.send_mail') as mocked_send_mail:
            response = self.client.post(reverse('lead-reminder-send', args=[lead.pk]))

        self.assertEqual(response.status_code, 302)
        mocked_send_mail.assert_called_once()

    def test_followup_list_page_shows_filters_and_followup_items(self):
        user = authenticate_test_client(self.client)
        today = timezone.now().date()
        create_lead(user, name='Asta', company='Studio A', status='new', next_follow_up=today, budget='500.00')
        create_lead(user, name='Marius', company='Studio M', status='contacted', next_follow_up=today - timedelta(days=3), budget='700.00')

        response = self.client.get(reverse('followup-list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Šiandien')
        self.assertContains(response, 'Vėluoja')
        self.assertContains(response, 'Šią savaitę')
        self.assertContains(response, 'Asta')


class EmailVerificationAndPasswordResetTests(TestCase):
    password = 'Sup3rSecret!pw'

    def register(self, email='new@example.com'):
        return self.client.post(reverse('register'), {
            'email': email,
            'password1': self.password,
            'password2': self.password,
        })

    def verification_token_from_outbox(self):
        match = re.search(r'/verify-email/([0-9a-f-]{36})/', mail.outbox[-1].body)
        return match.group(1)

    def test_register_sends_verification_email_and_shows_banner_until_verified(self):
        response = self.register()
        self.assertRedirects(response, reverse('dashboard'), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, settings.DEFAULT_FROM_EMAIL)
        self.assertEqual(mail.outbox[0].to, ['new@example.com'])
        self.assertContains(self.client.get(reverse('dashboard')), 'bn-verify-banner')

        user = User.objects.get(email='new@example.com')
        self.assertEqual(user.username, 'new@example.com')

    def test_verification_link_marks_profile_verified_and_hides_banner(self):
        self.register()
        token = self.verification_token_from_outbox()

        response = self.client.get(reverse('verify-email', args=[token]))
        self.assertContains(response, 'El. paštas patvirtintas')
        self.assertTrue(Profile.objects.get(user__email='new@example.com').email_verified)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'bn-verify-banner')

    def test_expired_verification_link_is_rejected(self):
        self.register()
        token = self.verification_token_from_outbox()
        EmailVerification.objects.filter(token=token).update(created_at=timezone.now() - timedelta(days=2))

        self.client.get(reverse('verify-email', args=[token]))
        self.assertFalse(Profile.objects.get(user__email='new@example.com').email_verified)

    def test_resend_sends_new_email_only_while_unverified(self):
        self.register()
        self.client.post(reverse('resend-verification'))
        self.assertEqual(len(mail.outbox), 2)

        token = self.verification_token_from_outbox()
        self.client.get(reverse('verify-email', args=[token]))
        self.client.post(reverse('resend-verification'))
        self.assertEqual(len(mail.outbox), 2)

    def test_password_reset_sends_confirm_link_to_registered_email(self):
        User.objects.create_user(username='reset@example.com', email='reset@example.com', password=self.password)

        response = self.client.post(reverse('password-reset'), {'email': 'reset@example.com'})
        self.assertRedirects(response, reverse('password-reset-done'), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, settings.DEFAULT_FROM_EMAIL)
        self.assertRegex(mail.outbox[0].body, r'http://testserver/reset/[^/]+/[^/]+/')

    def test_reset_link_lets_user_set_new_password(self):
        user = User.objects.create_user(username='reset@example.com', email='reset@example.com', password=self.password)
        self.client.post(reverse('password-reset'), {'email': 'reset@example.com'})
        link = re.search(r'http://testserver(/reset/[^\s]+/)', mail.outbox[0].body).group(1)

        first = self.client.get(link, follow=True)
        self.assertContains(first, 'Naujas slaptažodis')
        set_password_url = first.redirect_chain[-1][0]

        response = self.client.post(set_password_url, {
            'new_password1': 'An0ther!Secret',
            'new_password2': 'An0ther!Secret',
        })
        self.assertRedirects(response, reverse('password-reset-complete'), fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertTrue(user.check_password('An0ther!Secret'))


class FollowUpReminderTaskTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='StrongPass123!')
        self.profile = Profile.objects.create(user=self.user, reminder_days=1)
        self.today = timezone.localdate()

    def lead_due_in(self, days, **kwargs):
        kwargs.setdefault('name', 'Asta')
        return create_lead(self.user, next_follow_up=self.today + timedelta(days=days), **kwargs)

    def run_on(self, day):
        with patch('crm.tasks.timezone.localdate', return_value=day):
            send_follow_up_reminders()

    def test_reminder_goes_to_the_lead_owner_and_is_rendered(self):
        self.lead_due_in(0, status='contacted', email='lead@example.com')

        send_follow_up_reminders()

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['owner@example.com'])
        self.assertIn(f'Follow-up Date: {self.today:%Y-%m-%d}', message.body)
        self.assertIn('TODAY', message.body)
        self.assertNotIn('Status: \n', message.body)

    def test_running_again_does_not_send_twice(self):
        self.lead_due_in(1)

        for _ in range(3):
            send_follow_up_reminders()

        self.assertEqual(len(mail.outbox), 1)

    def test_one_reminder_in_advance_and_one_on_the_day(self):
        self.profile.reminder_days = 3
        self.profile.save()
        self.lead_due_in(5)

        sent_by_day = []
        for offset in range(7):
            mail.outbox.clear()
            self.run_on(self.today + timedelta(days=offset))
            sent_by_day.append(len(mail.outbox))

        self.assertEqual(sent_by_day, [0, 0, 1, 0, 0, 1, 0])

    def test_moving_the_follow_up_date_allows_a_new_reminder(self):
        lead = self.lead_due_in(0)
        send_follow_up_reminders()

        lead.next_follow_up = self.today + timedelta(days=1)
        lead.save()
        send_follow_up_reminders()

        self.assertEqual(len(mail.outbox), 2)

    def test_manual_reminder_activity_does_not_block_the_automatic_one(self):
        lead = self.lead_due_in(0)
        Activity.objects.create(lead=lead, action='reminder_sent', details='Priminimas išsiųstas', created_by=self.user)

        send_follow_up_reminders()

        self.assertEqual(len(mail.outbox), 1)

    def test_closed_overdue_and_far_leads_are_skipped(self):
        self.lead_due_in(0, status='won')
        self.lead_due_in(0, status='lost')
        self.lead_due_in(-1)
        self.lead_due_in(2)
        create_lead(self.user, name='No date')

        send_follow_up_reminders()

        self.assertEqual(mail.outbox, [])

    def test_owner_without_email_or_deactivated_is_skipped(self):
        self.lead_due_in(0)
        for fields in ({'email': '', 'is_active': True}, {'email': 'owner@example.com', 'is_active': False}):
            User.objects.filter(pk=self.user.pk).update(**fields)
            send_follow_up_reminders()

        self.assertEqual(mail.outbox, [])
        self.assertFalse(Activity.objects.exists())

    def test_failed_email_is_retried_and_does_not_stop_the_others(self):
        self.lead_due_in(0, name='First')
        self.lead_due_in(0, name='Second')
        from crm.tasks import send_mail as real_send_mail

        def fail_first(**kwargs):
            if 'First' in kwargs['subject']:
                raise OSError('SMTP is down')
            return real_send_mail(**kwargs)

        with patch('crm.tasks.send_mail', side_effect=fail_first):
            send_follow_up_reminders()
        self.assertEqual([m.subject for m in mail.outbox], ['Follow-up Reminder: Second'])

        send_follow_up_reminders()
        self.assertEqual([m.subject for m in mail.outbox], ['Follow-up Reminder: Second', 'Follow-up Reminder: First'])


class CeleryScheduleTests(TestCase):
    def test_crm_tasks_use_the_queue_the_worker_listens_to(self):
        route = celery_app.amqp.router.route({}, 'crm.tasks.send_follow_up_reminders')
        self.assertEqual(route['queue'].name, celery_app.conf.task_default_queue)

    def test_beat_replaces_the_old_schedule_stored_in_the_database(self):
        from django_celery_beat.models import IntervalSchedule, PeriodicTask
        from django_celery_beat.schedulers import DatabaseScheduler

        every_minute = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
        for name in settings.CELERY_BEAT_SCHEDULE:
            PeriodicTask.objects.create(name=name, task='old', interval=every_minute)

        DatabaseScheduler(app=celery_app)

        reminders = PeriodicTask.objects.get(name='send-follow-up-reminders')
        self.assertTrue(reminders.enabled)
        self.assertIsNone(reminders.interval)
        self.assertEqual((reminders.crontab.hour, reminders.crontab.minute), ('8', '0'))
        self.assertEqual(str(reminders.crontab.timezone), settings.CELERY_TIMEZONE)
        self.assertEqual(reminders.expire_seconds, 12 * 3600)
        self.assertFalse(PeriodicTask.objects.get(name='send-daily-reports').enabled)
        self.assertFalse(PeriodicTask.objects.get(name='cleanup-old-activities').enabled)

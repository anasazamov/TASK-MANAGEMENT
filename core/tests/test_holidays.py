import io
from datetime import date, datetime
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..attendance import service
from ..attendance.service import ingest_event
from ..models import AccessCard, Attendance, AttendanceAlert, Holiday, User
from ..views import my_month_rows

# Both are ordinary weekdays (Tuesday, Thursday of the week before), so only the holiday can make them quiet.
YEARLY, ENTERED, WORKDAY = date(2026, 12, 8), date(2026, 12, 3), date(2026, 12, 9)


def swipe(day, time='09:47:00'):
    return {'major': 5, 'minor': 1, 'time': f'{day} {time}', 'cardNo': '1000000001', 'employeeNoString': '',
            'name': 'X', 'doorNo': 1}


@override_settings(ATTENDANCE_DAY_START_HOUR=7, ATTENDANCE_LATE_HOUR=9, ATTENDANCE_DOOR_MAJOR=5,
                   ATTENDANCE_LATE_ALERT_HOUR=10, ATTENDANCE_ABSENT_HOUR=11, ATTENDANCE_WEEKEND_DAYS={5, 6},
                   ATTENDANCE_HIDDEN_DAYS={5, 6}, ATTENDANCE_HOLIDAYS={(12, 8)}, ATTENDANCE_EXEMPT_ROLES=['chair'],
                   TELEGRAM_BOT_TOKEN='')
class HolidayTests(TestCase):
    def setUp(self):
        make = User.objects.create_user
        self.employee = make('xodim', full_name='Sinov Xodim', role='employee', telegram_id=5001, password='x')
        self.secretary = make('kotib', full_name='Sinov Kotib', role='secretary', telegram_id=5002, password='x')
        AccessCard.objects.create(user=self.employee, card_no='1000000001')
        Holiday.objects.create(date=ENTERED, name='Farmon bilan dam olish')

    def test_yearly_and_entered_days_are_holidays(self):
        self.assertTrue(service.is_holiday(YEARLY))
        self.assertTrue(service.is_holiday(date(2027, 12, 8)))            # every year
        self.assertTrue(service.is_holiday(ENTERED))
        self.assertFalse(service.is_holiday(date(2027, 12, 3)))          # an entered day is that year's only
        self.assertFalse(service.is_holiday(WORKDAY))
        self.assertEqual(service.holidays(date(2026, 12, 1), date(2026, 12, 31)), {YEARLY, ENTERED})

    @patch('core.notifications.telegram.configured', return_value=True)
    @patch('core.notifications.telegram.message', return_value=True)
    def test_no_late_or_absent_messages(self, message, configured):
        for day in (YEARLY, ENTERED):
            moment = timezone.make_aware(datetime(day.year, day.month, day.day, 11, 5))
            with patch('django.utils.timezone.localtime', return_value=timezone.localtime(moment)):
                call_command('attendance_alerts', stdout=io.StringIO())
        self.assertEqual(message.call_count, 0)
        self.assertFalse(AttendanceAlert.objects.exists())
        moment = timezone.make_aware(datetime(2026, 12, 9, 11, 5))
        with patch('django.utils.timezone.localtime', return_value=timezone.localtime(moment)):
            call_command('attendance_alerts', stdout=io.StringIO())
        self.assertEqual({call.args[0] for call in message.call_args_list}, {self.employee, self.secretary})

    @patch('core.notifications.telegram.configured', return_value=True)
    @patch('core.notifications.telegram.message', return_value=True)
    def test_an_entry_is_kept_quietly(self, message, configured):
        with self.captureOnCommitCallbacks(execute=True):
            result = ingest_event(swipe(YEARLY))
        self.assertEqual(result['reason'], 'hidden_day')
        self.assertTrue(Attendance.objects.filter(user=self.employee, date=YEARLY).exists())
        self.assertEqual(message.call_count, 0)

    def test_shown_as_a_day_off(self):
        ingest_event(swipe(ENTERED))
        rows = {row['date']: row for row in my_month_rows(self.employee, date(2026, 12, 1), date(2026, 12, 11),
                                                          date(2026, 12, 1))}
        self.assertEqual((rows[YEARLY]['state'], rows[ENTERED]['state']), ('weekend', 'weekend'))
        self.assertIsNone(rows[ENTERED]['attendance'])
        self.assertFalse(rows[YEARLY]['can_request'])
        self.assertEqual(rows[WORKDAY]['state'], 'absent')
        self.client.force_login(self.secretary)
        page = self.client.get(reverse('attendance_daily'), {'date': str(ENTERED)})
        self.assertContains(page, 'Dam olish kuni')
        self.assertNotContains(page, 'Sinov Xodim')

    def test_the_page_adds_and_removes_days(self):
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse('holidays')).status_code, 403)
        self.client.force_login(self.secretary)
        page = self.client.get(reverse('holidays'))
        self.assertContains(page, 'Farmon bilan dam olish')
        self.assertContains(page, 'Konstitutsiya kuni')
        self.client.post(reverse('holidays'), {'date': '2027-03-10', 'name': 'Ramazon hayiti'})
        added = Holiday.objects.get(date=date(2027, 3, 10))
        self.assertEqual((added.name, added.created_by), ('Ramazon hayiti', self.secretary))
        # Twice, a yearly date, or half a form: nothing new.
        for values in ({'date': '2027-03-10', 'name': 'Yana'}, {'date': '2027-12-08', 'name': 'Konstitutsiya'},
                       {'date': '', 'name': 'Sanasiz'}, {'date': '2027-04-01', 'name': ' '}):
            self.client.post(reverse('holidays'), values)
        self.assertEqual(Holiday.objects.count(), 2)
        self.client.post(reverse('holidays'), {'remove': str(added.pk)})
        self.assertFalse(Holiday.objects.filter(pk=added.pk).exists())

    def test_a_run_of_days_is_entered_at_once(self):
        self.client.force_login(self.secretary)
        # 6–10 December; the 8th is a yearly holiday already and is not entered twice.
        self.client.post(reverse('holidays'), {'date': '2027-12-06', 'until': '2027-12-10', 'name': 'Uzoq dam olish'})
        entered = set(Holiday.objects.filter(name='Uzoq dam olish').values_list('date', flat=True))
        self.assertEqual(entered, {date(2027, 12, day) for day in (6, 7, 9, 10)})
        self.assertTrue(all(service.is_holiday(date(2027, 12, day)) for day in range(6, 11)))
        before = Holiday.objects.count()
        for values in ({'date': '2027-12-06', 'until': '2027-12-10', 'name': 'Yana'},        # all taken
                       {'date': '2028-05-10', 'until': '2028-05-01', 'name': 'Teskari'},
                       {'date': '2028-05-01', 'until': '2028-07-01', 'name': 'Juda uzun'},
                       {'date': '2028-05-01', 'until': 'xato', 'name': 'Buzuq'}):
            self.client.post(reverse('holidays'), values)
        self.assertEqual(Holiday.objects.count(), before)

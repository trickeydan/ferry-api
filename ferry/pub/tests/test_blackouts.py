from datetime import UTC, date, datetime
from http import HTTPStatus
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from ferry.accounts.factories import PersonFactory
from ferry.accounts.models import Person, User
from ferry.conftest import APITest
from ferry.pub.models import Pub, PubBlackoutPeriod, PubEvent


@pytest.fixture
def christmas() -> PubBlackoutPeriod:
    return PubBlackoutPeriod.objects.create(
        name="Christmas", start_date=date(2026, 12, 24), end_date=date(2026, 12, 26)
    )


@pytest.mark.django_db
class TestPubBlackoutPeriod:
    def test_database_rejects_start_after_end(self) -> None:
        with pytest.raises(IntegrityError):
            PubBlackoutPeriod.objects.create(
                name="Backwards", start_date=date(2026, 12, 26), end_date=date(2026, 12, 24)
            )

    def test_covering_is_inclusive(self, christmas: PubBlackoutPeriod) -> None:
        covered = [PubBlackoutPeriod.objects.covering(date(2026, 12, d)).exists() for d in (23, 24, 25, 26, 27)]
        assert covered == [False, True, True, True, False]


@pytest.mark.django_db
class TestPubEventBlackoutValidation(APITest):
    def post(self, client: Client, user: User, timestamp: str) -> Any:
        pub = Pub.objects.create(name="The Test Pub", emoji="🍺", map_url="https://example.com/map")
        return client.post(
            reverse("api-2.0.0:events-list"),
            headers=self.get_headers(user),
            content_type="application/json",
            data={"timestamp": timestamp, "pub": str(pub.id), "created_by": str(PersonFactory().id)},
        )

    def test_create_during_blackout_is_rejected(
        self, client: Client, admin_user: User, christmas: PubBlackoutPeriod
    ) -> None:
        response = self.post(client, admin_user, "2026-12-25T20:00:00+00:00")

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "Christmas" in response.json()["timestamp"][0]
        assert not PubEvent.objects.exists()

    def test_create_uses_local_date(self, client: Client, admin_user: User, christmas: PubBlackoutPeriod) -> None:
        # December is GMT, so 23:30 UTC on the 26th is still the 26th in London.
        response = self.post(client, admin_user, "2026-12-26T23:30:00+00:00")

        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_create_outside_blackout_is_allowed(
        self, client: Client, admin_user: User, christmas: PubBlackoutPeriod
    ) -> None:
        response = self.post(client, admin_user, "2026-12-27T20:00:00+00:00")

        assert response.status_code == HTTPStatus.CREATED

    def test_updating_existing_event_in_blackout_is_allowed(self, client: Client, admin_user: User) -> None:
        pub = Pub.objects.create(name="The Test Pub", emoji="🍺", map_url="https://example.com/map")
        event = PubEvent.objects.create(
            timestamp=datetime(2026, 12, 25, 20, tzinfo=UTC),
            pub=pub,
            created_by=PersonFactory(),  # type: ignore[misc]
        )
        PubBlackoutPeriod.objects.create(name="Christmas", start_date=date(2026, 12, 24), end_date=date(2026, 12, 26))

        response = client.patch(
            reverse("api-2.0.0:events-detail", args=[event.id]),
            headers=self.get_headers(admin_user),
            content_type="application/json",
            data={"discord_id": 1234},
        )

        assert response.status_code == HTTPStatus.OK

    def test_model_clean_rejects_new_event_in_blackout(self, christmas: PubBlackoutPeriod) -> None:
        pub = Pub.objects.create(name="The Test Pub", emoji="🍺", map_url="https://example.com/map")
        event = PubEvent(
            timestamp=datetime(2026, 12, 25, 20, tzinfo=UTC),
            pub=pub,
            created_by=PersonFactory(),  # type: ignore[misc]
        )

        with pytest.raises(ValidationError):
            event.clean()


@pytest.mark.django_db
class TestPubBlackoutPeriodEndpoint(APITest):
    def test_list(self, client: Client, admin_user: User, christmas: PubBlackoutPeriod) -> None:
        person = PersonFactory()
        christmas.created_by = person  # type: ignore[assignment]
        christmas.save()

        response = client.get(reverse("api-2.0.0:blackouts-list"), headers=self.get_headers(admin_user))

        assert response.status_code == HTTPStatus.OK
        assert response.json()["results"] == [
            {
                "id": str(christmas.id),
                "name": "Christmas",
                "start_date": "2026-12-24",
                "end_date": "2026-12-26",
                "created_by": str(person.id),
            }
        ]

    def test_filter_by_dates(self, client: Client, admin_user: User, christmas: PubBlackoutPeriod) -> None:
        easter = PubBlackoutPeriod.objects.create(
            name="Easter", start_date=date(2027, 3, 26), end_date=date(2027, 3, 29)
        )

        headers = self.get_headers(admin_user)

        def ids(params: dict[str, str]) -> list[str]:
            response = client.get(reverse("api-2.0.0:blackouts-list"), params, headers=headers)
            return [period["id"] for period in response.json()["results"]]

        assert ids({"start_date": "2026-12-24"}) == [str(christmas.id)]
        assert ids({"start_date__gte": "2027-01-01"}) == [str(easter.id)]
        assert ids({"start_date__lte": "2027-01-01"}) == [str(christmas.id)]
        assert ids({"end_date": "2026-12-26"}) == [str(christmas.id)]
        assert ids({"end_date__gte": "2027-01-01"}) == [str(easter.id)]
        assert ids({"end_date__lte": "2027-01-01"}) == [str(christmas.id)]

    def test_is_read_only(self, client: Client, admin_user: User) -> None:
        response = client.post(
            reverse("api-2.0.0:blackouts-list"),
            headers=self.get_headers(admin_user),
            content_type="application/json",
            data={"name": "x", "start_date": "2026-12-24", "end_date": "2026-12-26"},
        )

        assert response.status_code == HTTPStatus.METHOD_NOT_ALLOWED


@pytest.mark.django_db
class TestPubBlackoutPeriodAdmin:
    def test_created_by_is_set_from_the_logged_in_user(self, client: Client, person: Person) -> None:
        user = User.objects.create(username="staff", is_staff=True, is_superuser=True, person=person)
        client.force_login(user)

        response = client.post(
            reverse("admin:pub_pubblackoutperiod_add"),
            {"name": "Easter", "start_date": "2027-03-26", "end_date": "2027-03-29"},
        )

        assert response.status_code == HTTPStatus.FOUND
        assert PubBlackoutPeriod.objects.get(name="Easter").created_by == person

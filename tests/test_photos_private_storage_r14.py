"""Round 14 (review of #448): profile photos live in the private bucket, and the move is idempotent."""
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage

import pytest

from base.media import UPLOAD_KINDS
from base.storage_backends import PrivateDocumentStorage
from servers.auth_user import photo_storage
from servers.driver.models import Driver

pytestmark = pytest.mark.django_db

PNG = b'\x89PNG\r\n\x1a\n' + b'photo'


@pytest.fixture
def stores(tmp_path):
    return (FileSystemStorage(location=str(tmp_path / 'public')),
            FileSystemStorage(location=str(tmp_path / 'private')))


def test_both_columns_and_upload_kinds_are_private():
    from django.contrib.auth import get_user_model

    assert isinstance(get_user_model()._meta.get_field('avatar').storage, PrivateDocumentStorage)
    assert isinstance(Driver._meta.get_field('photo_pending').storage, PrivateDocumentStorage)
    assert UPLOAD_KINDS['avatar']['visibility'] == 'private'
    assert UPLOAD_KINDS['photo_pending']['visibility'] == 'private'


def test_move_copies_under_the_same_key_deletes_the_public_copy_and_is_idempotent(stores):
    public, private = stores
    name = public.save('avatars/' + 'a' * 32 + '.png', ContentFile(PNG))
    counts = photo_storage.move_to_private([name, 'avatars/gone.png'], public, private)
    assert counts == {'moved': 1, 'already_private': 0, 'missing': 1, 'failed': 0}
    assert not public.exists(name)
    with private.open(name, 'rb') as fh:
        assert fh.read() == PNG
    again = photo_storage.move_to_private([name], public, private)
    assert again == {'moved': 0, 'already_private': 1, 'missing': 0, 'failed': 0}


def test_a_leftover_public_copy_is_removed_when_the_private_one_exists(stores):
    public, private = stores
    name = 'driver_photos/' + 'b' * 32 + '.png'
    public.save(name, ContentFile(PNG))
    private.save(name, ContentFile(PNG))
    assert photo_storage.move_to_private([name], public, private)['already_private'] == 1
    assert not public.exists(name)


def test_a_failure_is_counted_and_keeps_the_public_copy(stores, monkeypatch):
    public, private = stores
    name = public.save('avatars/' + 'c' * 32 + '.png', ContentFile(PNG))
    monkeypatch.setattr(private, 'save', lambda *a, **k: (_ for _ in ()).throw(OSError('store down')))
    assert photo_storage.move_to_private([name], public, private)['failed'] == 1
    assert public.exists(name)


def test_run_moves_what_the_rows_name(stores, monkeypatch, auth_client_driver):
    public, private = stores
    _, user = auth_client_driver
    avatar = public.save('avatars/' + 'd' * 32 + '.png', ContentFile(PNG))
    pending = public.save('driver_photos/' + 'e' * 32 + '.png', ContentFile(PNG))
    type(user).objects.filter(pk=user.pk).update(avatar=avatar)
    Driver.objects.filter(user_id=user).update(photo_pending=pending)
    monkeypatch.setattr('base.storage_backends.public_media_storage', lambda: public)
    monkeypatch.setattr('base.storage_backends.private_document_storage', lambda: private)
    from django.apps import apps

    assert photo_storage.run(apps.get_model)['moved'] == 2
    assert private.exists(avatar) and private.exists(pending)
    assert photo_storage.run(apps.get_model) == {'moved': 0, 'already_private': 2, 'missing': 0, 'failed': 0}

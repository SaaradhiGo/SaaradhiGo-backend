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


def test_one_bucket_for_both_skips_the_move_and_keeps_the_only_copy(tmp_path, monkeypatch, auth_client_driver):
    """Review of round 14: without AWS_S3_PRIVATE_BUCKET_NAME both storages are one bucket, and the
    'already private' branch used to delete the only copy."""
    shared = FileSystemStorage(location=str(tmp_path / 'one'))
    _, user = auth_client_driver
    avatar = shared.save('avatars/' + 'f' * 32 + '.png', ContentFile(PNG))
    type(user).objects.filter(pk=user.pk).update(avatar=avatar)
    monkeypatch.setattr('base.storage_backends.public_media_storage',
                        lambda: FileSystemStorage(location=str(tmp_path / 'one')))
    monkeypatch.setattr('base.storage_backends.private_document_storage',
                        lambda: FileSystemStorage(location=str(tmp_path / 'one')))
    from django.apps import apps

    counts = photo_storage.run(apps.get_model)
    assert counts['skipped_same_bucket'] >= 1 and counts['moved'] == 0
    assert shared.exists(avatar)


def test_the_reverse_copies_back_to_public(stores, monkeypatch, auth_client_driver):
    public, private = stores
    _, user = auth_client_driver
    avatar = private.save('avatars/' + 'g' * 32 + '.png', ContentFile(PNG))
    type(user).objects.filter(pk=user.pk).update(avatar=avatar)
    monkeypatch.setattr('base.storage_backends.public_media_storage', lambda: public)
    monkeypatch.setattr('base.storage_backends.private_document_storage', lambda: private)
    from django.apps import apps

    assert photo_storage.run(apps.get_model, back=True)['moved'] == 1
    assert public.exists(avatar) and not private.exists(avatar)


def test_erasure_removes_a_leftover_public_copy(stores, monkeypatch):
    public, private = stores
    name = public.save('avatars/' + 'h' * 32 + '.png', ContentFile(PNG))
    monkeypatch.setattr('base.storage_backends.public_media_storage', lambda: public)
    monkeypatch.setattr('base.storage_backends.private_document_storage', lambda: private)
    assert photo_storage.delete_public_leftover(name) is True
    assert not public.exists(name)
    assert photo_storage.delete_public_leftover('') is False


def test_s3_stores_are_one_place_without_a_private_bucket(settings):
    from base.storage_backends import private_document_storage, public_media_storage

    settings.AWS_STORAGE_BUCKET_NAME = 'media-bucket'
    settings.AWS_S3_PRIVATE_BUCKET_NAME = ''
    assert photo_storage.same_place(public_media_storage(), private_document_storage())
    settings.AWS_S3_PRIVATE_BUCKET_NAME = 'private-bucket'
    assert not photo_storage.same_place(public_media_storage(), private_document_storage())


def test_a_private_copy_of_another_size_keeps_the_public_one(stores):
    """Owner, 25 Dec: never delete a photo unless the private copy is confirmed."""
    public, private = stores
    name = 'vehicle_pics/' + 'd' * 32 + '.png'
    public.save(name, ContentFile(PNG))
    private.save(name, ContentFile(PNG[:4]))
    assert photo_storage.move_to_private([name], public, private)['failed'] == 1
    assert public.exists(name)


def test_a_copy_that_lands_short_keeps_the_public_one(stores, monkeypatch):
    public, private = stores
    name = public.save('vehicle_pics/' + 'e' * 32 + '.png', ContentFile(PNG))
    monkeypatch.setattr(private, 'size', lambda n: 3)
    assert photo_storage.move_to_private([name], public, private)['failed'] == 1
    assert public.exists(name)

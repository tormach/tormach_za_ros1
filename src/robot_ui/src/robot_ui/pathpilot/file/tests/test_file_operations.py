import os

import pytest

from robot_ui.pathpilot.file import FileOperations


@pytest.fixture
def directory(tmpdir):
    dir_ = tmpdir.mkdir("eager")
    dir_.join('file1.py').write('coffee')
    dir_.join('file2.py').write('tea')
    subdir = dir_.mkdir('subdir')
    subdir.join('file3.tmp').write('mate')
    subdir.mkdir('subdir2')
    return dir_


@pytest.fixture
def directory2(tmpdir):
    return tmpdir.mkdir("feel")


def test_creating_a_new_folder_works(directory):
    operations = FileOperations(path=str(directory))

    result = operations.createFolder('new_folder')

    assert 'new_folder' in os.listdir(str(directory))
    assert result is True


def test_creating_new_folder_that_already_exists_fails(directory):
    operations = FileOperations(path=str(directory))

    result = operations.createFolder('subdir')

    assert result is False


def test_new_program_path_adds_py(directory):
    operations = FileOperations(path=str(directory))

    path = operations.newProgramPath('new_program')

    assert path == os.path.join(str(directory), 'new_program.py')


def test_new_program_path_keeps_py(directory):
    operations = FileOperations(path=str(directory))

    path = operations.newProgramPath('new_program.py')

    assert path == os.path.join(str(directory), 'new_program.py')


@pytest.mark.parametrize('name', ['file1', 'file1.py', 'subdir.py'])
def test_new_program_path_is_empty_when_name_exists(directory, name):
    directory.mkdir('subdir.py')
    operations = FileOperations(path=str(directory))

    assert operations.newProgramPath(name) == ''


@pytest.mark.parametrize('name', ['', '.py', 'a/b'])
def test_new_program_path_is_empty_for_invalid_name(directory, name):
    operations = FileOperations(path=str(directory))

    assert operations.newProgramPath(name) == ''


def test_deleting_file_and_folder_selection_works(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['subdir', 'file2.py']

    result = operations.deleteAll()

    files = os.listdir(str(directory))
    assert 'subdir' not in files
    assert 'file2.py' not in files
    assert result is True


def test_deleting_file_that_does_not_exist_fails(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['notexistent.file']

    result = operations.deleteAll()

    assert result is False


def test_deleting_broken_selection_fails(directory):
    operations = FileOperations(path=str(directory))
    operations.files = [None]

    result = operations.deleteAll()

    assert result is False


def test_renaming_directory_works(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['subdir']

    result = operations.rename('newname')

    files = os.listdir(str(directory))
    assert 'newname' in files
    assert result is True


def test_renaming_directory_that_does_not_exist_fails(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['nonexistent']

    result = operations.rename('newname')

    assert result is False


def test_renaming_program_without_extension_keeps_py(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['file1.py']

    result = operations.rename('renamed')

    files = os.listdir(str(directory))
    assert 'renamed.py' in files
    assert 'renamed' not in files
    assert result is True


def test_renaming_program_with_extension_keeps_name(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['file1.py']

    result = operations.rename('renamed.py')

    assert 'renamed.py' in os.listdir(str(directory))
    assert result is True


def test_renaming_non_program_file_does_not_add_py(directory):
    operations = FileOperations(path=os.path.join(str(directory), 'subdir'))
    operations.files = ['file3.tmp']

    result = operations.rename('notes')

    assert 'notes' in os.listdir(os.path.join(str(directory), 'subdir'))
    assert result is True


def test_renaming_directory_named_like_program_does_not_add_py(directory):
    directory.mkdir('folder.py')
    operations = FileOperations(path=str(directory))
    operations.files = ['folder.py']

    assert operations.renameTarget('folder') == 'folder'


def test_renaming_onto_existing_file_fails_and_keeps_both(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['file1.py']

    result = operations.rename('file2')

    assert result is False
    assert directory.join('file1.py').read() == 'coffee'
    assert directory.join('file2.py').read() == 'tea'


def test_renaming_to_same_name_works(directory):
    operations = FileOperations(path=str(directory))
    operations.files = ['file1.py']

    result = operations.rename('file1')

    assert result is True
    assert 'file1.py' in os.listdir(str(directory))


def test_copying_files_and_directories_works(directory, directory2):
    operations = FileOperations(path=str(directory))
    operations.files = ['file1.py', 'subdir']

    result = operations.copyTo(str(directory2))

    assert result is True
    assert str(directory) != str(directory2)
    files = os.listdir(str(directory2))
    assert 'file1.py' in files
    assert 'subdir' in files
    files2 = os.listdir(os.path.join(str(directory2), 'subdir'))
    assert 'file3.tmp' in files2


def test_copying_files_and_directories_that_do_not_exist_fails(
    directory, directory2
):
    operations = FileOperations(path=str(directory))
    operations.files = ["wonder.py"]

    result = operations.copyTo(str(directory2))

    assert result is False


def test_copy_to_path_that_does_not_exist_fails(directory, directory2):
    operations = FileOperations(path=str(directory))
    operations.files = ['file2.py']

    result = operations.copyTo(os.path.join(str(directory2), "dnW"))

    assert result is False


def test_moving_files_and_directories_works(directory, directory2):
    operations = FileOperations(path=str(directory))
    operations.files = ['file1.py', 'subdir']

    result = operations.moveTo(str(directory2))

    assert result is True
    assert str(directory) != str(directory2)
    files = os.listdir(str(directory2))
    assert 'file1.py' in files
    assert 'subdir' in files
    files2 = os.listdir(os.path.join(str(directory2), 'subdir'))
    assert 'file3.tmp' in files2
    files = os.listdir(str(directory))
    assert 'file1.py' not in files
    assert 'subdir' not in files


def test_moving_files_and_directories_that_do_not_exist_fails(
    directory, directory2
):
    operations = FileOperations(path=str(directory))
    operations.files = ["wonder.py"]

    result = operations.moveTo(str(directory2))

    assert result is False


def test_moving_to_path_that_does_not_exist_fails(directory, directory2):
    operations = FileOperations(path=str(directory))
    operations.files = ['file2.py']

    result = operations.moveTo(os.path.join(str(directory2), "dnW"))

    assert result is False

"""在沙箱内安全打开工作区中的输入和输出文件。"""

from textwrap import dedent


OPEN_WORKSPACE_DIRECTORY = dedent("""\
    import os

    def open_workspace_directory(name):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        workspace = os.open('/workspace', flags)
        try:
            return os.open(name, flags, dir_fd=workspace)
        finally:
            os.close(workspace)
    """)

WRITE_INPUT = OPEN_WORKSPACE_DIRECTORY + dedent("""\
    import io
    import shutil
    import stat
    import sys
    import uuid

    def install_input(source):
        directory = open_workspace_directory('input')
        temporary = '.upload-' + uuid.uuid4().hex
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(descriptor, 'wb') as target:
                shutil.copyfileobj(source, target)
            os.replace(temporary, sys.argv[1], src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            os.close(directory)

    if len(sys.argv) == 2:
        os.makedirs('/workspace/input', exist_ok=True)
        install_input(sys.stdin.buffer)
    else:
        staged = sys.argv[2]
        try:
            descriptor = os.open(staged, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as source:
                metadata = os.fstat(source.fileno())
                limit = int(sys.argv[3])
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limit:
                    sys.exit('input-invalid')
                content = source.read(limit + 1)
                if len(content) > limit:
                    sys.exit('input-invalid')
                install_input(io.BytesIO(content))
        finally:
            os.unlink(staged)
    """)

READ_REPORT = OPEN_WORKSPACE_DIRECTORY + dedent("""\
    import base64
    import hashlib
    import stat
    import sys

    try:
        directory = open_workspace_directory('output')
        try:
            descriptor = os.open(sys.argv[2], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(descriptor, 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                sys.exit('report-not-regular')
            limit = int(sys.argv[1])
            content = source.read(limit + 1)
    except FileNotFoundError:
        sys.exit('report-missing')
    except OSError:
        sys.exit('report-not-regular')

    if len(content) > limit:
        sys.exit('report-too-large')
    if len(sys.argv) == 4 and sys.argv[3] == '--base64':
        encoded = base64.b64encode(content)
        sys.stdout.buffer.write(hashlib.sha256(content).hexdigest().encode('ascii') + b'\\n')
        for offset in range(0, len(encoded), 4096):
            sys.stdout.buffer.write(encoded[offset:offset + 4096] + b'\\n')
    else:
        sys.stdout.buffer.write(content)
    """)

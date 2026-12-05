# Run the face recognition attendance app

These steps are for the project on your Linux computer. Run the commands from a terminal.

## 1. Prepare the Python environment

On this computer, the project already has a `venv` with the dependencies installed. Go to the project folder:

```bash
cd ~/Desktop/face_recognition_attendance
```

On a fresh checkout, or if Python reports a missing package, use the project’s virtual environment and install the dependencies:

```bash
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
venv/bin/python -m pip install --no-deps face_recognition
```

## 2. Choose a camera and start the dashboard

### Dahua DSS classroom camera

The app reads the DSS connection settings from the private `.env` file in the project folder. Your current file already contains the server address, username, and media address settings used by your preview script. Keep that file outside Git and enter the password at the hidden prompt.

Your DSS server’s certificate does not currently verify against this computer’s normal certificate store. For repeatable startup, get **one** of the following from your teacher or IT and configure it in the private `.env` file:

- If IT provides a trusted CA bundle and the server URL matches its certificate, set `DSS_CA_BUNDLE` to the full path of the bundle on your computer.
- If IT provides the server certificate’s SHA-256 fingerprint, set `DSS_CERT_SHA256` to that fingerprint. The app accepts only that exact certificate. If the server certificate changes, verify the replacement fingerprint with IT before updating it.

Start the app:

```bash
venv/bin/python src/webapp.py --dss --port 5001
```

If normal certificate verification fails and there is no trust setting, startup displays the certificate's SHA-256 fingerprint. Compare it with the fingerprint from your teacher or IT. Then type **s** to save the matching fingerprint to your private `.env`, **r** to use it for this run, or press **Enter** to cancel. A saved fingerprint is verified on future runs. A changed certificate requires review before its replacement can be saved.

Type the DSS password when the terminal asks for it and press **Enter**. The terminal leaves the input blank as you type. Once Flask reports that it is running, open [the attendance dashboard](http://127.0.0.1:5001/). Keep the terminal open while you use the dashboard.

On **Live Attendance**, click **Load DSS cameras**, select the classroom camera, and click **Preview Camera**. Check that the picture shows the intended classroom before starting the session.

Live attendance uses the bundled [OpenCV YuNet detector](https://github.com/opencv/opencv_zoo/tree/47534e27c9851bb1128ccc0102f1145e27f23f98/models/face_detection_yunet) at the original camera resolution. Existing student enrollments work with the detector. If a face remains too small, blurred, or blocked in the preview, adjust the camera's view before taking attendance.

### Local webcam

This mode lets you practice attendance while the DSS certificate or connection is being set up:

```bash
venv/bin/python src/webapp.py --port 5001
```

Open the same dashboard, leave **Local webcam** selected, and click **Preview Camera**.

## 3. Prepare the course and take attendance

1. Open **Courses** and select the course you want to use. Check that the expected students are on its roster. If you need to add a student, first enroll them from the local webcam or a clear photo in **Student Enrollment**, then add them to the course.
2. Return to **Live Attendance**. Choose the course and camera, confirm the preview, and click **Take Attendance**.
3. Watch the list of students marked present. The session ends automatically after 10 minutes. Click **End Session** to finish early.
4. Open **Session Results**, select the session, and review the present and absent list. Use **Export CSV** if you need a file. The app stores these results locally in `data/attendance.db`.

To stop the dashboard, end any active session and press **Ctrl+C** in the terminal.

## Troubleshoot

| What you see | What to check |
| --- | --- |
| The dashboard will not open | Check the terminal for the password prompt or startup error. Open the port printed by Flask. If port `5001` is in use, stop the old dashboard or start this one with another port such as `--port 5002`. |
| There is no **Load DSS cameras** button | Start the dashboard with `--dss` and reload it at the port printed by Flask. |
| **Load DSS cameras** shows a certificate error | Stop the dashboard and rerun it with `--dss` in a terminal. Confirm the approved certificate when prompted, or correct the configured CA bundle or fingerprint if you already set one. |
| **Load DSS cameras** shows a login error | Check the configured username and restart the dashboard to enter the password again. |
| Cameras load, but the preview fails | Close the standalone DSS preview for that camera and retry. If the standalone script needs a specific media address index, set `DSS_ADDRESS_INDEX` to the same zero-based index in `.env` and restart. Check the server’s media address settings if the camera still gives no frames. |
| Preview works, but the app misses a student | Verify the student is on the selected course roster and that their enrollment photo is clear. Check whether their face is large enough and well lit in the classroom preview. Review the results against the class attendance before using the CSV. |

To run the automated tests yourself:

```bash
venv/bin/python -m unittest discover -s tests
```

The automated tests use simulated DSS traffic and camera frames. To verify the real classroom feed, start **Preview Camera** with your DSS account and check that it displays live video.

//! Regression guard for atomic release updates and exact tag selection.

use std::fs;

fn script() -> String {
    fs::read_to_string(format!(
        "{}/scripts/version-and-commit.rs",
        env!("CARGO_MANIFEST_DIR")
    ))
    .unwrap()
    .replace("\r\n", "\n")
}

#[test]
fn the_release_branch_and_annotated_tag_are_pushed_together() {
    let source = script();
    let tag = source
        .find(r#"&["tag", "-a", "-m", tag_msg, "--", tag_name, &commit]"#)
        .unwrap();
    let push = source.find(r#""--atomic","#).unwrap();
    assert!(tag < push, "both refs must exist before the atomic push");
    assert!(source.contains(r#"format!("{tag_ref}:{tag_ref}")"#));
    assert!(source.contains(r#""--no-follow-tags","#));
    assert_eq!(source.matches(r#""push","#).count(), 1);
}
